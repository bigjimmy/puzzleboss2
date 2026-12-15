"""PuzzleBoss core library — configuration, logging, database helpers, and email."""

import yaml
import sys
import os
import hmac
import secrets
import inspect
import datetime
import smtplib
import MySQLdb
import MySQLdb.cursors
import json
from email.message import EmailMessage

# Global config variable for YAML config
config = None
huntfolderid = "undefined"

# Pre-initialize configstruct with default LOGLEVEL
configstruct = {"LOGLEVEL": "4"}

# Track last config refresh time for periodic refresh
_last_config_refresh = None
CONFIG_REFRESH_INTERVAL = 30  # seconds


def mysql_tls_options(config):
    """MySQLdb.connect() keyword arguments for the MYSQL.SSL block in puzzleboss.yaml.

    No SSL block: {} (plain connection).
    SSL block:    TLS is required. The connection is encrypted but the server
                  certificate is NOT checked, so HOST can be an alias such as a
                  CNAME to an RDS endpoint, which no certificate names.
    SSL.VERIFY:   when true, the certificate is also verified against SSL.CA
                  and HOST must be a name on the certificate.

    Without VERIFY the CA is deliberately not passed: the client library
    verifies the chain and host name whenever it is given one, whatever
    ssl_mode says. Optional CERT/KEY (client certificate) pass through.
    """
    ssl = config.get("MYSQL", {}).get("SSL")
    if not ssl:
        return {}

    verify = str(ssl.get("VERIFY", "")).strip().lower() in ("true", "1", "yes")
    files = {k.lower(): ssl[k] for k in ("CERT", "KEY") if k in ssl}
    if verify:
        if "CA" not in ssl:
            raise ValueError("MYSQL.SSL.VERIFY is set but MYSQL.SSL.CA is missing")
        files["ca"] = ssl["CA"]

    options = {"ssl_mode": "VERIFY_IDENTITY" if verify else "REQUIRED"}
    if files:
        options["ssl"] = files
    return options


def create_db_connection():
    """Create a new MySQLdb connection using the global config.

    Returns a connection with DictCursor and utf8mb4 charset.
    This centralizes connection parameters so all consumers (bigjimmybot,
    pbrest, scripts) use identical settings.
    """
    connect_params = {
        "host": config["MYSQL"]["HOST"],
        "user": config["MYSQL"]["USERNAME"],
        "passwd": config["MYSQL"]["PASSWORD"],
        "db": config["MYSQL"]["DATABASE"],
        "cursorclass": MySQLdb.cursors.DictCursor,
        "charset": "utf8mb4",
    }
    connect_params.update(mysql_tls_options(config))
    return MySQLdb.connect(**connect_params)


def configure_flask_mysql(app):
    """Configure a Flask app's MYSQL_* settings from the global config.

    Call this before creating a Flask-MySQLdb MySQL(app) instance.
    Centralizes config so pbrest.py doesn't duplicate connection parameters.
    """
    app.config["MYSQL_HOST"] = config["MYSQL"]["HOST"]
    app.config["MYSQL_USER"] = config["MYSQL"]["USERNAME"]
    app.config["MYSQL_PASSWORD"] = config["MYSQL"]["PASSWORD"]
    app.config["MYSQL_DB"] = config["MYSQL"]["DATABASE"]
    app.config["MYSQL_CURSORCLASS"] = "DictCursor"
    app.config["MYSQL_CHARSET"] = "utf8mb4"
    tls = mysql_tls_options(config)
    if tls:
        app.config["MYSQL_CUSTOM_OPTIONS"] = tls


def maybe_refresh_config():
    """Refresh config if enough time has passed since last refresh.
    Call this periodically (e.g., on each request) to ensure config stays current.
    """
    global _last_config_refresh
    import time

    now = time.time()
    if (
        _last_config_refresh is None
        or (now - _last_config_refresh) >= CONFIG_REFRESH_INTERVAL
    ):
        try:
            refresh_config()
            _last_config_refresh = now
        except Exception as e:
            # Don't crash on refresh failure, just log it
            debug_log(2, f"Config refresh failed: {e}")


def debug_log(sev, message):
    # Levels:
    # 0 = emergency
    # 1 = error
    # 2 = warning
    # 3 = info
    # 4 = debug
    # 5 = trace

    if int(configstruct["LOGLEVEL"]) >= sev:
        timestamp = datetime.datetime.now(tz=datetime.timezone.utc).isoformat()
        print(
            f"[{timestamp}] [SEV{sev}] {inspect.currentframe().f_back.f_code.co_name}: {message}",
            flush=True,
        )
    return None


def yaml_allow_username_override():
    """ALLOW_USERNAME_OVERRIDE as configured in puzzleboss.yaml, normalized to
    the "true"/"false" strings the PHP frontend compares against.

    This key is deploy-time only: it is honored ONLY from the YAML file,
    never from the DB config table (a runtime config write must not be able
    to enable the auth-bypass ?assumedid= mechanism). Absent means "false".
    """
    val = (config or {}).get("ALLOW_USERNAME_OVERRIDE")
    return "true" if str(val).lower() == "true" else "false"


# Last DB value warned about for ALLOW_USERNAME_OVERRIDE, so the conflict
# warning fires once per value instead of on every 30s refresh.
_warned_username_override_value = None


def refresh_config():
    """Reload configuration from both YAML file and database.
    Only updates and logs if there are actual changes.

    Raises on YAML or DB failure — callers decide whether that's fatal.
    Startup (the module-level load below) exits; periodic refreshes
    (maybe_refresh_config, bigjimmybot's loop) catch and keep serving
    with stale config.
    """
    global configstruct, config, _last_config_refresh
    global _warned_username_override_value
    import time

    # Reload YAML config (rarely changes at runtime, so no comparison)
    try:
        with open("puzzleboss.yaml") as f:
            config = yaml.load(f, Loader=yaml.FullLoader)
    except Exception as e:
        debug_log(1, f"Error reading YAML configuration: {e}")
        raise

    # Reload database config with change detection
    try:
        connect_params = {
            "host": config["MYSQL"]["HOST"],
            "user": config["MYSQL"]["USERNAME"],
            "passwd": config["MYSQL"]["PASSWORD"],
            "db": config["MYSQL"]["DATABASE"],
        }
        connect_params.update(mysql_tls_options(config))

        db_connection = MySQLdb.connect(**connect_params)
        cursor = db_connection.cursor()
        # Explicit columns: dict(configdump) below needs exactly 2-tuples,
        # and the config table also carries a `secret` flag column.
        cursor.execute("SELECT `key`, `val` FROM config")
        configdump = cursor.fetchall()
        db_connection.close()

        new_config = dict(configdump)
        _last_config_refresh = time.time()  # Update timestamp

        # ALLOW_USERNAME_OVERRIDE honors only the YAML value — override any
        # DB row before the change-detection comparison so a conflicting row
        # neither takes effect nor spams the change log every refresh.
        forced_override = yaml_allow_username_override()
        db_override = new_config.get("ALLOW_USERNAME_OVERRIDE")
        if (
            db_override is not None
            and str(db_override).lower() != forced_override
            and db_override != _warned_username_override_value
        ):
            debug_log(
                2,
                f"Ignoring config-table ALLOW_USERNAME_OVERRIDE={db_override!r}: "
                f"this key is honored only from puzzleboss.yaml (={forced_override})",
            )
            _warned_username_override_value = db_override
        new_config["ALLOW_USERNAME_OVERRIDE"] = forced_override

        # Check if this is initial load (only default LOGLEVEL present)
        is_initial_load = len(configstruct) <= 1 and "LOGLEVEL" in configstruct

        if is_initial_load:
            # Initial load - just set config, no comparison
            configstruct.clear()
            configstruct.update(new_config)
            debug_log(3, "Initial configuration loaded")
        else:
            # Compare and detect changes
            changes_found = False

            # Check for modified or new keys
            for key, value in new_config.items():
                old_value = configstruct.get(key)
                if old_value != value:
                    if old_value is None:
                        display_val = (
                            value if len(str(value)) <= 80 else f"{str(value)[:77]}..."
                        )
                        debug_log(3, f"Config added: {key} = {display_val}")
                    else:
                        display_old = (
                            str(old_value)
                            if len(str(old_value)) <= 40
                            else f"{str(old_value)[:37]}..."
                        )
                        display_new = (
                            str(value)
                            if len(str(value)) <= 40
                            else f"{str(value)[:37]}..."
                        )
                        debug_log(
                            3, f"Config changed: {key}: {display_old} -> {display_new}"
                        )
                    changes_found = True

            # Check for removed keys
            for key in configstruct:
                if key not in new_config:
                    debug_log(3, f"Config removed: {key}")
                    changes_found = True

            # Only update if there were changes
            if changes_found:
                configstruct.clear()
                configstruct.update(new_config)
                debug_log(3, "Configuration updated with changes")
            else:
                debug_log(5, "Configuration checked, no changes detected")

    except Exception as e:
        debug_log(1, f"Error reading database configuration: {e}")
        raise


# Initial configuration load. Only the startup load is fatal: a process
# that never got a config can't serve, but a running process with a stale
# config can (periodic refresh failures are caught by the callers).
try:
    refresh_config()
except Exception as e:
    debug_log(0, f"FATAL EXCEPTION during initial configuration load: {e}")
    sys.exit(255)


# --- Wiki RAG embedding model ---------------------------------------------
# Lives here (not in pbllmlib) so scripts/wiki_indexer.py can import it
# without importing pbllmlib, whose import starts a background indexing
# thread — a standalone indexer run must not trigger a second one.
DEFAULT_EMBEDDING_MODEL = "gemini-embedding-001"


def embedding_model_id(name):
    """Normalize GEMINI_EMBEDDING_MODEL to the 'models/<name>' form the SDK expects."""
    name = (name or DEFAULT_EMBEDDING_MODEL).strip()
    return name if name.startswith("models/") else "models/" + name


# --- Config secret redaction and internal-token auth ---------------------
#
# GET /config and GET /huntinfo dump the config table, which holds secrets
# (SERVICE_ACCOUNT_JSON is a Domain-Wide Delegation key). API responses are
# redacted by default; server-side consumers that legitimately need secret
# values (config.php admin page, account signup page, pbmail_inbox) present
# the shared internal token, provisioned in puzzleboss.yaml (API.INTERNAL_TOKEN)
# or the INTERNAL_TOKEN environment variable. The token authenticates the
# *trusted server-side tier*, not a user — user-level authz (puzztech) stays
# in the PHP layer, which checks privs before attaching the token.
#
# Secrecy classification is "flag as authority, heuristic as fallback":
# the config table's `secret` column (operator-editable per key) is the
# authoritative signal, and the name-pattern heuristic below is a safety net
# so a forgotten flag on a conventionally-named key still fails closed.
# A key is secret if EITHER says so.

REDACTED_SENTINEL = "********"

# Explicit secret keys that no substring pattern catches.
_SECRET_CONFIG_EXACT = {"SERVICE_ACCOUNT_JSON"}

# Case-insensitive substring patterns. Deliberately "API_KEY" and not "KEY":
# RECAPTCHA_SITE_KEY is public by design and the frontend needs it.
_SECRET_CONFIG_PATTERNS = (
    "API_KEY",
    "SECRET",
    "PASSWORD",
    "TOKEN",
    "WEBHOOK",
    "COOKIE",
)


def is_secret_config_key(key):
    """Name-pattern heuristic: True if the key NAME looks like a secret.

    This is the fallback classifier — the authoritative signal is the
    config table's `secret` flag (see is_secret_config_entry).
    """
    upper = key.upper()
    if upper in _SECRET_CONFIG_EXACT:
        return True
    return any(pattern in upper for pattern in _SECRET_CONFIG_PATTERNS)


def is_secret_config_entry(key, flagged=None):
    """True if a config entry is secret: flag as authority, heuristic as fallback.

    flagged is the set of keys whose `secret` column is 1 (may be None when
    the caller has no flag data, e.g. a pre-migration database).
    """
    if flagged and key in flagged:
        return True
    return is_secret_config_key(key)


def secret_config_keys(config_dict, flagged=None):
    """Sorted list of the keys in config_dict classified as secret
    (flag OR heuristic). Exposed to clients as the response's secret_keys
    field so display logic shares the server's classification."""
    return sorted(key for key in config_dict if is_secret_config_entry(key, flagged))


def redact_config(config_dict, flagged=None):
    """Return a copy of a config dict with secret values replaced by a sentinel.

    Secrecy is flag-OR-heuristic (see is_secret_config_entry). Response shape
    is preserved: every key stays present so consumers doing
    config["SOME_KEY"] don't break. Empty values pass through unredacted —
    an unset secret shows as unset, not as a phantom value.
    """
    return {
        key: REDACTED_SENTINEL if val and is_secret_config_entry(key, flagged) else val
        for key, val in config_dict.items()
    }


def get_internal_token():
    """The shared internal token, or None if unconfigured.

    Environment variable wins over YAML so deployments can inject the token
    without touching the config file; both are deploy-time channels (in prod
    the yaml itself arrives via Secrets Manager at container start).
    """
    token = os.environ.get("INTERNAL_TOKEN")
    if token:
        return token
    try:
        return (config or {}).get("API", {}).get("INTERNAL_TOKEN") or None
    except AttributeError:
        return None


def internal_token_valid(provided):
    """Constant-time check of a caller-supplied token. Fails closed:
    no configured token, or no provided token, means not privileged."""
    expected = get_internal_token()
    if not expected or not provided:
        return False
    return hmac.compare_digest(str(provided), str(expected))


def sanitize_puzzle_name(text):
    import re

    if text is None:
        return ""
    # Keep alphanumeric, emoji, and common punctuation
    # Remove spaces and problematic URL/filename chars
    sanitized = re.sub(r'[\x00-\x1F\x7F<>:"\\|?* ]', "", text)
    # Trim whitespace
    return sanitized.strip()


def generate_temp_password(length=18):
    """Random one-time password for a freshly (re)created Google Workspace
    account. URL-safe, so it survives being pasted from an email client
    without mangling. Callers must never persist this -- Google is told
    changePasswordAtNextLogin=True, so it is single-use by design; the only
    durable copy is the email sent to the account owner.
    """
    return secrets.token_urlsafe(length)


def _send_registration_email(to_email, subject, body):
    """Send one transactional signup email via MAILRELAY. Returns "OK" or the
    error string. Never logs the body: signup mail carries credentials
    (verification links, one-time passwords)."""
    try:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = configstruct["REGEMAIL"]
        msg["To"] = to_email
        msg.set_content(body)
        # The relay is SendGrid, which rewrites every URL in the body into an
        # unreadable ct.sendgrid.net click-tracking link. On a signup mail that
        # is actively harmful: the verification link and the accounts.google.com
        # sign-in link both become opaque redirects that look like phishing.
        msg["X-SMTPAPI"] = json.dumps(
            {"filters": {"clicktrack": {"settings": {"enable": 0}}}}
        )
        s = smtplib.SMTP(configstruct["MAILRELAY"])
        s.send_message(msg)
        s.quit()
    except Exception as e:
        errmsg = str(e)
        debug_log(2, f"Exception sending email ({subject!r}) to {to_email}: {errmsg}")
        return errmsg
    return "OK"


def email_temp_password(email, fullname, username, temp_password, reissued=False):
    """Email a newly (re)issued Google Workspace temp password to the account
    owner. Only called after the recipient has already clicked the
    verification link, so this address has already been confirmed reachable
    by the person completing signup -- same trust boundary as the
    verification email itself.

    reissued=True means an earlier password email for this account is now
    invalid; the copy says so, since the recipient may have both in their inbox.
    """
    debug_log(4, f"start for email: {email} reissued={reissued}")

    team_name = configstruct["TEAMNAME"]
    domain = configstruct["DOMAINNAME"]
    full_username = f"{username}@{domain}"

    if reissued:
        subject = f"{team_name} - your Google account password has been reissued"
        intro = f"""We've issued a new temporary password for your {team_name} Google account: {full_username}

Any password we emailed you earlier no longer works -- use this one instead."""
    else:
        subject = f"{team_name} - your Google account is ready"
        intro = f"Your {team_name} Google account is ready: {full_username}"

    messagecontent = f"""Hi {fullname},

{intro}

Temporary password: {temp_password}

Sign in at https://accounts.google.com/ with the address and password above.
Google will immediately ask you to choose your own password -- this
temporary one only works once, so please sign in and change it as soon as
you can. If you lose it before your first sign-in, ask @Puzztech to send you
a new one.

If you did not request this account, please contact @Puzztech immediately.

Thanks,
The {team_name} Puzzletech Team

---
This is an automated message from {team_name} registration system.
"""
    return _send_registration_email(email, subject, messagecontent)


def email_user_verification(email, code, fullname, username):
    debug_log(4, f"start for email: {email}")

    verification_url = f"{configstruct['ACCT_URI']}/index.php?code={code}"
    team_name = configstruct["TEAMNAME"]

    messagecontent = f"""Hi {fullname},

Welcome to {team_name}! To complete your account setup, please visit the link below:

{verification_url}

Account details:
- Username: {username}
- Display name: {fullname}

This link will finish creating your account so you can access our puzzle-solving tools.

If you did not request this account, you can safely ignore this email.

Thanks,
The {team_name} Puzzletech Team

---
This is an automated message from {team_name} registration system.
"""
    # Body deliberately not logged: the verification URL is the bearer
    # credential for GET /finishaccount.
    return _send_registration_email(
        email, f"{team_name} - Complete your account registration", messagecontent
    )


# Business logic functions for solver assignment and round completion


def check_round_completion(round_id, conn):
    """Check if all meta puzzles in a round are solved and update round status accordingly."""
    round_id = int(round_id)
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT COUNT(*) as total, SUM(CASE WHEN status = 'Solved' THEN 1 ELSE 0 END) as solved
            FROM puzzle
            WHERE round_id = %s AND ismeta = 1
            """,
            (round_id,),
        )
        result = cursor.fetchone()
        if result["total"] > 0 and result["total"] == result["solved"]:
            # All meta puzzles are solved, mark the round as solved
            cursor.execute(
                "UPDATE round SET status = 'Solved' WHERE id = %s", (round_id,)
            )
            conn.commit()
            _invalidate_cache(conn)
            debug_log(
                3, f"Round {round_id} marked as solved - all meta puzzles completed"
            )
        elif result["total"] > 0 and result["total"] != result["solved"]:
            # Not all meta puzzles are solved, ensure round is not marked as solved
            cursor.execute(
                "UPDATE round SET status = 'New' WHERE id = %s AND status = 'Solved'",
                (round_id,),
            )
            if cursor.rowcount > 0:
                conn.commit()
                _invalidate_cache(conn)
                debug_log(
                    3,
                    f"Round {round_id} unmarked as solved - not all meta puzzles completed",
                )
    except Exception as e:
        debug_log(
            1, f"Error checking round completion status for round {round_id}: {e}"
        )


def assign_solver_to_puzzle(puzzle_id, solver_id, conn, source="system"):
    """Assign a solver to a puzzle, unassigning from any other puzzle first.

    This is the single unified entry point for all solver assignment — from
    pbrest.py API endpoints, bigjimmybot auto-assignment, or any future caller.

    Invariants enforced here (so callers don't need to):
        - Puzzle must exist
        - Cannot assign to a solved puzzle
        - Solver must exist
        - Auto-transitions New/Abandoned → Being worked
        - Logs "assignment" activity for the assignment
        - Unassigns solver from any other puzzle, in the same transaction
          (a rejected assignment leaves the solver where it was)

    Args:
        puzzle_id: Puzzle database ID (int or string, normalized to int)
        solver_id: Solver database ID (int or string, normalized to int)
        conn: Database connection
        source: Caller identity for activity logging (default "system").
                Typical values: "puzzleboss", "bigjimmybot"

    Raises:
        ValueError: If puzzle doesn't exist, is solved, or solver doesn't exist
    """
    solver_id = int(solver_id)  # Normalize: 101 whether caller passes 101 or "101"
    puzzle_id = int(puzzle_id)
    debug_log(4, f"Started with puzzle id {puzzle_id}")
    cursor = conn.cursor()

    # Concurrency: current_solvers and solver_history are JSON read-modify-
    # writes, so two unlocked assignments can each overwrite the other's
    # change (one solver silently dropped), or move one solver onto two
    # puzzles. Locks, always in the same order so they can't deadlock:
    #   1. the solver row, serializing every assignment of this solver;
    #   2. the affected puzzle rows, ascending id (InnoDB locks in scan order).
    # Everything commits once, which releases both.
    # Commit first so this is a fresh transaction: under REPEATABLE READ the
    # plain read below must take its snapshot after the solver lock, or it
    # can miss an assignment that committed while we waited.
    conn.commit()

    # Validate solver exists (and lock it)
    cursor.execute("SELECT id FROM solver WHERE id = %s FOR UPDATE", (solver_id,))
    if cursor.fetchone() is None:
        conn.rollback()
        raise ValueError(f"Solver {solver_id} does not exist")

    # Find any other puzzle the solver is currently on.
    # JSON_TABLE with INT PATH extracts solver_ids as integers for comparison.
    cursor.execute(
        """
        SELECT DISTINCT p.id FROM puzzle p,
        JSON_TABLE(
            p.current_solvers,
            '$.solvers[*]' COLUMNS (
                solver_id INT PATH '$.solver_id'
            )
        ) AS jt
        WHERE jt.solver_id = %s
    """,
        (solver_id,),
    )
    puzzle_ids = sorted({row["id"] for row in cursor.fetchall()} | {puzzle_id})
    cursor.execute(
        "SELECT id, current_solvers, solver_history, status FROM puzzle "
        f"WHERE id IN ({', '.join(['%s'] * len(puzzle_ids))}) ORDER BY id FOR UPDATE",
        tuple(puzzle_ids),
    )
    rows = {row["id"]: row for row in cursor.fetchall()}

    # Fetch puzzle and validate it exists and is not solved
    row = rows.get(puzzle_id)
    if row is None:
        conn.rollback()
        raise ValueError(f"Puzzle {puzzle_id} does not exist")
    if row["status"] == "Solved":
        conn.rollback()
        raise ValueError(
            f"Cannot assign solver to puzzle {puzzle_id} - puzzle is already solved"
        )

    # Unassign from the other puzzles
    for other_id, other in rows.items():
        if other_id == puzzle_id:
            continue
        others = json.loads(other["current_solvers"] or '{"solvers": []}')
        others["solvers"] = [
            s for s in others["solvers"] if s["solver_id"] != solver_id
        ]
        cursor.execute(
            "UPDATE puzzle SET current_solvers = %s WHERE id = %s",
            (json.dumps(others), other_id),
        )

    current_solvers = json.loads(row["current_solvers"] or '{"solvers": []}')
    if not any(s["solver_id"] == solver_id for s in current_solvers["solvers"]):
        current_solvers["solvers"].append({"solver_id": solver_id})
        cursor.execute(
            "UPDATE puzzle SET current_solvers = %s WHERE id = %s",
            (json.dumps(current_solvers), puzzle_id),
        )

    # Update history
    history = json.loads(row["solver_history"] or '{"solvers": []}')
    if not any(s["solver_id"] == solver_id for s in history["solvers"]):
        history["solvers"].append({"solver_id": solver_id})
        debug_log(
            5, f"Storing solver_history for puzzle {puzzle_id}: {json.dumps(history)}"
        )
        cursor.execute(
            "UPDATE puzzle SET solver_history = %s WHERE id = %s",
            (json.dumps(history), puzzle_id),
        )

    conn.commit()

    # Transition puzzle out of "New" or "Abandoned" when a solver is assigned.
    # Use update_puzzle_field so the status-change activity logging invariant
    # fires. After the commit: it commits on its own.
    if row["status"] in ("New", "Abandoned"):
        debug_log(
            3,
            f"Auto-transitioning puzzle {puzzle_id} from '{row['status']}' to 'Being worked'",
        )
        update_puzzle_field(puzzle_id, "status", "Being worked", conn, source)

    # Invariant: all assignments are logged as "assignment" activity.
    log_activity(puzzle_id, "assignment", solver_id, source, conn)


def unassign_solver_from_puzzle(puzzle_id, solver_id, conn, source="system"):
    """Unassign a solver from a puzzle's current solvers list.

    Args:
        puzzle_id: Puzzle database ID (int or string, normalized to int)
        solver_id: Solver database ID (int or string, normalized to int)
        conn: Database connection
        source: Caller identity for activity logging (default "system").

    Raises:
        ValueError: If puzzle doesn't exist
    """
    solver_id = int(solver_id)  # Normalize to int
    puzzle_id = int(puzzle_id)
    cursor = conn.cursor()

    # Row lock until the commit below, so a concurrent assignment to this
    # puzzle can't be overwritten by our read-modify-write.
    cursor.execute(
        "SELECT current_solvers FROM puzzle WHERE id = %s FOR UPDATE",
        (puzzle_id,),
    )
    row = cursor.fetchone()
    if row is None:
        conn.rollback()
        raise ValueError(f"Puzzle {puzzle_id} does not exist")

    current_solvers_str = row["current_solvers"] or json.dumps({"solvers": []})
    current_solvers = json.loads(current_solvers_str)

    current_solvers["solvers"] = [
        s for s in current_solvers["solvers"] if s["solver_id"] != solver_id
    ]

    cursor.execute(
        "UPDATE puzzle SET current_solvers = %s WHERE id = %s",
        (json.dumps(current_solvers), puzzle_id),
    )

    conn.commit()


def clear_puzzle_solvers(puzzle_id, conn):
    """Clear all solvers from a puzzle's current solvers list."""
    puzzle_id = int(puzzle_id)
    cursor = conn.cursor()

    # Clear current solvers
    cursor.execute(
        """
        UPDATE puzzle
        SET current_solvers = '{"solvers": []}'
        WHERE id = %s
    """,
        (puzzle_id,),
    )

    conn.commit()


# The solver row that stands for "nobody in particular": automated actions,
# and API writes that arrive without a known user (puzzcord, scripts).
SYSTEM_SOLVER_ID = 100

# Activity types that mean "this solver is working on this puzzle": a sheet
# edit, an assignment, or an explicit interaction. Status changes, notes and
# other edits ('status', 'comment', 'change', 'solve', 'create') are now
# attributed to the person who made them, but marking some puzzle "Needs
# eyes" is not working on it, so bigjimmybot's auto-assignment looks only at
# these types when it asks what a solver last did.
SOLVER_WORK_ACTIVITY_TYPES = ("revise", "assignment", "interact")


def log_activity(puzzle_id, activity_type, solver_id, source, conn, timestamp=None):
    """
    Log an activity entry to the activity table.

    Non-raising: on failure, logs a SEV1 error and returns False. This ensures
    that a logging failure never rolls back an already-committed mutation or
    prevents subsequent operations in the same call chain.

    Args:
        puzzle_id: Puzzle database ID
        activity_type: Type of activity ('create', 'revise', 'comment', 'interact',
            'solve', 'change', 'status', 'assignment')
        solver_id: Solver database ID who performed the activity (100 = system sentinel)
        source: Source of activity ('puzzleboss', 'bigjimmybot')
        conn: Database connection
        timestamp: Optional Unix timestamp to use instead of CURRENT_TIMESTAMP.
            When provided, the activity's `time` column is set to this value
            (via FROM_UNIXTIME). This is important for sheet-edit activity so
            the recorded time matches the actual Google Sheet edit time, not
            the server time when bigjimmybot processes it.

    Returns:
        True on success, False on failure
    """
    try:
        puzzle_id = int(puzzle_id)
        solver_id = int(solver_id)
        cursor = conn.cursor()
        if timestamp is not None:
            cursor.execute(
                "INSERT INTO activity (puzzle_id, solver_id, source, type, time) VALUES (%s, %s, %s, %s, FROM_UNIXTIME(%s))",
                (puzzle_id, solver_id, source, activity_type, timestamp),
            )
        else:
            cursor.execute(
                "INSERT INTO activity (puzzle_id, solver_id, source, type) VALUES (%s, %s, %s, %s)",
                (puzzle_id, solver_id, source, activity_type),
            )
        conn.commit()
        _write_through_lastact(puzzle_id, conn)
        return True
    except Exception as e:
        debug_log(
            1,
            f"CRITICAL: Failed to log activity (puzzle={puzzle_id}, type={activity_type}, solver={solver_id}, source={source}): {e}",
        )
        return False


def serialize_activity(row):
    """Return a copy of an activity row with time converted to ISO 8601 string.

    MySQL returns time as a datetime object, which json.dumps() cannot
    serialize. Used for activity rows headed into the Redis lastact hash
    or JSON API responses.
    """
    if not row or not row.get("time"):
        return row
    row = dict(row)
    row["time"] = row["time"].isoformat()
    return row


def _write_through_lastact(puzzle_id, conn):
    """Refresh a puzzle's entry in the Redis lastact hash after an activity
    insert.

    Re-queries the canonical latest row (indexed, sub-ms) instead of assuming
    the just-inserted row is the latest: bigjimmybot logs sheet edits with
    historical timestamps that can be older than the current entry.

    Fail-safe: a miss leaves the entry stale until the puzzle's next
    activity; /all readers also self-heal via their DB fallback.

    No-op when Redis is unavailable/disabled — checked before any DB work,
    so a logging insert with caching off costs nothing extra (the common
    case: prod before cutover, and every bigjimmybot revise).
    """
    try:
        import pbcachelib

        pbcachelib.ensure_cache_initialized(conn)
        if pbcachelib.rc is None:
            return
        row = get_last_activity_for_puzzle(puzzle_id, conn)
        if row:
            pbcachelib.lastact_set(puzzle_id, serialize_activity(row))
    except ImportError:
        pass  # pbcachelib/redis not installed — no cache to write through
    except Exception as e:
        debug_log(3, f"lastact write-through failed for puzzle {puzzle_id}: {e}")


def get_solver_by_name_from_db(name, conn):
    """
    Get solver by username from database.

    Args:
        name: Solver username
        conn: Database connection

    Returns:
        Solver dict from solver_view if found, None if not found

    Raises:
        Exception: If database query fails
    """
    cursor = conn.cursor()
    cursor.execute("SELECT * from solver_view where name = %s", (name,))
    return cursor.fetchone()


def solver_exists(identifier, conn):
    """
    Check if a solver exists in the database.

    Args:
        identifier: Either solver ID (int) or username (str)
        conn: Database connection

    Returns:
        True if solver exists, False otherwise
    """
    try:
        cursor = conn.cursor()

        # Check by id if integer, by name if string
        if isinstance(identifier, int):
            cursor.execute("SELECT id FROM solver WHERE id = %s", (identifier,))
        else:
            cursor.execute("SELECT id FROM solver WHERE name = %s", (identifier,))

        solver = cursor.fetchone()
        return solver is not None
    except Exception:
        return False


# Puzzle fields whose changes alter the /all blob's structural content and
# therefore invalidate it. Everything else (xyzloc, comments, sheetcount,
# lastact, ...) rides the blob's 15s TTL — high-churn fields must not blow
# the cache. See REDIS_MIGRATION.md "Invalidation allowlist".
STRUCTURAL_PUZZLE_FIELDS = {"status", "name", "round_id", "answer", "ismeta"}

# Columns of the puzzle table that update_puzzle_field may interpolate as a
# SQL identifier. Must track the puzzle table schema (scripts/puzzleboss.sql);
# `id` is deliberately excluded.
PUZZLE_UPDATABLE_COLUMNS = frozenset(
    {
        "name",
        "puzzle_uri",
        "drive_uri",
        "chat_channel_id",
        "chat_channel_link",
        "comments",
        "status",
        "answer",
        "round_id",
        "drive_id",
        "xyzloc",
        "chat_channel_name",
        "ismeta",
        "current_solvers",
        "solver_history",
        "sheetcount",
        "sheetenabled",
        "tags",
    }
)


def _invalidate_cache(conn):
    """Invalidate the puzzle/round cache after a structural database mutation.

    Uses a lazy import to avoid circular dependency (pbcachelib imports pblib).
    Fails silently if cache is not available — cache misses are safe, stale data is not.
    """
    try:
        from pbcachelib import invalidate_all_cache

        invalidate_all_cache(conn)
    except ImportError:
        pass  # pbcachelib/redis not installed — no cache to invalidate
    except Exception as e:
        debug_log(3, f"Cache invalidation failed: {e}")


def update_puzzle_field(
    puzzle_id, field, value, conn, source="system", solver_id=SYSTEM_SOLVER_ID
):
    """
    Update a single puzzle field in the database.

    Args:
        puzzle_id: Puzzle database ID
        field: Field name to update
        value: New value for the field
        conn: Database connection
        source: Caller identity for activity logging (default "system")
        solver_id: Who made the change, for the "status" activity row
            (default: the system solver)

    Special handling:
        - 'solvers' field: Uses assign_solver_to_puzzle() or clear_puzzle_solvers()
        - 'status' field: Auto-logs "status" activity (except for "Solved",
          which is logged as "solve" by the answer handler in pbrest.py)
        - Other fields: Direct UPDATE query
        - Structural mutations (STRUCTURAL_PUZZLE_FIELDS) invalidate the /all blob.

    Raises:
        Exception: If database update fails
    """
    puzzle_id = int(puzzle_id)
    if field == "solvers":
        # Handle solver assignments using unified functions
        if value:  # Assign solver
            assign_solver_to_puzzle(puzzle_id, value, conn, source)
        else:  # Clear all solvers
            clear_puzzle_solvers(puzzle_id, conn)
    else:
        # Handle other puzzle updates. field is interpolated as a SQL
        # identifier, so it must be on the schema allowlist.
        if field not in PUZZLE_UPDATABLE_COLUMNS:
            raise ValueError(f"Invalid puzzle field: {field}")
        cursor = conn.cursor()
        cursor.execute(
            f"UPDATE puzzle SET {field} = %s WHERE id = %s", (value, puzzle_id)
        )
        conn.commit()

        # Invariant: all non-Solved status changes are logged as "status" activity.
        # "Solved" is excluded because solves are logged as "solve" type via the
        # answer handler — logging "status" here would duplicate it.
        if field == "status" and value != "Solved":
            log_activity(puzzle_id, "status", int(solver_id), source, conn)

    # Invariant: structural puzzle mutations invalidate the cached /all blob,
    # automatically for all callers (pbrest, bigjimmybot, future processes).
    # Non-structural fields ride the blob's 15s TTL — invalidating for them
    # couples cache lifetime to high-churn writes (see REDIS_MIGRATION.md).
    if field in STRUCTURAL_PUZZLE_FIELDS:
        _invalidate_cache(conn)


def get_solver_by_id_from_db(solver_id, conn, lastact_types=None):
    """Get solver by ID from database, including last activity.

    Args:
        solver_id: Solver database ID
        conn: Database connection
        lastact_types: Optional activity types to restrict 'lastact' to
            (see get_last_activity_for_solver)

    Returns:
        Solver dict from solver_view with 'lastact' key added, or None if not found.
    """
    solver_id = int(solver_id)
    cursor = conn.cursor()
    cursor.execute("SELECT * from solver_view where id = %s", (solver_id,))
    solver = cursor.fetchone()
    if solver is None:
        return None
    solver["lastact"] = get_last_activity_for_solver(
        solver_id, conn, types=lastact_types
    )
    return solver


def get_last_activity_for_solver(solver_id, conn, types=None):
    """Get the most recent activity record for a solver.

    Args:
        solver_id: Solver database ID
        conn: Database connection
        types: Optional iterable of activity types to consider. None means
            any type. bigjimmybot passes SOLVER_WORK_ACTIVITY_TYPES so a
            status change or note by the solver does not count as work.

    Returns:
        Activity dict with 'time' as datetime object, or None if no activity.
    """
    solver_id = int(solver_id)
    cursor = conn.cursor()
    if types is None:
        cursor.execute(
            "SELECT * from activity where solver_id = %s ORDER BY time DESC LIMIT 1",
            (solver_id,),
        )
    else:
        types = tuple(types)
        placeholders = ", ".join(["%s"] * len(types))
        cursor.execute(
            f"SELECT * from activity where solver_id = %s AND type IN ({placeholders}) "
            "ORDER BY time DESC LIMIT 1",
            (solver_id, *types),
        )
    return cursor.fetchone()


def get_last_sheet_activity_for_puzzle(puzzle_id, conn):
    """Get the last 'revise' type activity for a puzzle (sheet edits only).

    Args:
        puzzle_id: Puzzle database ID
        conn: Database connection

    Returns:
        Activity dict with 'time' as datetime object, or None if no activity.
    """
    puzzle_id = int(puzzle_id)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * from activity where puzzle_id = %s AND type = 'revise' ORDER BY time DESC LIMIT 1",
        (puzzle_id,),
    )
    return cursor.fetchone()


def get_last_activity_for_puzzle(puzzle_id, conn):
    """Get the most recent activity record for a puzzle (any type).

    Args:
        puzzle_id: Puzzle database ID
        conn: Database connection

    Returns:
        Activity dict with 'time' as datetime object, or None if no activity.
    """
    puzzle_id = int(puzzle_id)
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * from activity where puzzle_id = %s ORDER BY time DESC, id DESC LIMIT 1",
        (puzzle_id,),
    )
    return cursor.fetchone()


def update_botstat(key, value, conn):
    """Insert or update a bot statistic.

    Args:
        key: Stat key name
        value: Stat value (string)
        conn: Database connection
    """
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO botstats (`key`, `val`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `val`=%s",
        (key, value, value),
    )
    conn.commit()


def increment_botstat(stat_name, conn, amount=1):
    """Increment a counter in the botstats table (atomic upsert).

    Args:
        stat_name: The botstats key to increment
        conn: Database connection
        amount: How much to add (default 1)
    """
    try:
        amount = int(amount)
        cursor = conn.cursor()
        # Use INSERT ... ON DUPLICATE KEY to atomically increment
        cursor.execute(
            """INSERT INTO botstats (`key`, `val`) VALUES (%s, %s)
               ON DUPLICATE KEY UPDATE `val` = CAST(`val` AS UNSIGNED) + %s""",
            (stat_name, str(amount), amount),
        )
        conn.commit()
    except Exception as e:
        debug_log(3, f"increment_botstat error for {stat_name}: {e}")


# Botstats counters for puzzle-sheet tracker activation (exported through
# METRICS_METADATA / www/metrics.php). Written to the database by whichever
# process did the work, so API-side failures reach Prometheus too: the
# in-memory pbgooglelib quota counter is only published by bigjimmybot.
SHEET_STAT_ACTIVATIONS = "sheet_tracking_activations_total"
SHEET_STAT_ACTIVATION_FAILURES = "sheet_tracking_activation_failures_total"
SHEET_STAT_RATE_LIMITED = "sheet_tracking_rate_limited_total"
SHEET_STAT_FALLBACKS = "sheet_tracking_fallbacks_total"
SHEET_STAT_TEMPLATE_COPIES = "sheet_tracking_template_copies_total"


def record_sheet_activation_stats(result, conn):
    """Count one Apps Script activation attempt (a pbgooglelib
    try_activate_puzzle_sheet result dict) in botstats. Never raises."""
    try:
        hits = int(result.get("rate_limited_hits") or 0)
        if hits:
            increment_botstat(SHEET_STAT_RATE_LIMITED, conn, hits)
        status = result.get("status")
        if status == "activated":
            increment_botstat(SHEET_STAT_ACTIVATIONS, conn)
        elif status in ("rate_limited", "failed"):
            increment_botstat(SHEET_STAT_ACTIVATION_FAILURES, conn)
    except Exception as e:
        debug_log(3, f"record_sheet_activation_stats error: {e}")


def get_all_rounds_with_puzzles(conn):
    """Fetch all rounds with their nested puzzles from database.

    Args:
        conn: Database connection

    Returns:
        List of round dicts, each with a 'puzzles' key containing list of puzzle dicts.
    """
    cursor = conn.cursor()
    cursor.execute("SELECT * from puzzle_view")
    puzzle_view = cursor.fetchall()

    all_puzzles = {}
    for puzzle in puzzle_view:
        all_puzzles[puzzle["id"]] = puzzle

    cursor.execute("SELECT * from round_view")
    round_view = cursor.fetchall()

    def is_int(val):
        try:
            int(val)
            return True
        except Exception:
            return False

    rounds = []
    for rnd in round_view:
        if "puzzles" in rnd and rnd["puzzles"]:
            rnd["puzzles"] = [
                all_puzzles[int(pid)]
                for pid in rnd["puzzles"].split(",")
                if is_int(pid) and int(pid) in all_puzzles
            ]
        else:
            rnd["puzzles"] = []
        rounds.append(rnd)

    return rounds
