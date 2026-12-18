"""PuzzleBoss REST API — Flask server for puzzle/round/solver management."""

import MySQLdb
import sys
import time
import flasgger
import pblib
import traceback
import json
import os
import re
from flask import Flask, g, request, Response
from flask_restful import Api
from flask_mysqldb import MySQL
from pblib import (
    debug_log,
    config,
    configstruct,
    maybe_refresh_config,
    configure_flask_mysql,
    get_solver_by_name_from_db,
    get_solver_by_id_from_db,
    get_last_activity_for_puzzle,
    get_last_sheet_activity_for_puzzle,
    get_last_activity_for_solver,
    log_activity,
    assign_solver_to_puzzle,
    unassign_solver_from_puzzle,
    clear_puzzle_solvers,
    check_round_completion,
    update_puzzle_field,
    update_botstat,
    increment_botstat,
    sanitize_puzzle_name,
    email_user_verification,
    email_temp_password,
    solver_exists,
    redact_config,
    internal_token_valid,
    secret_config_keys,
)
import pbgooglelib
from pbgooglelib import (
    initdrive,
    create_puzzle_sheet_with_tracking,
    create_round_folder,
    delete_puzzle_sheet,
    try_activate_puzzle_sheet,
    provision_new_google_user,
    delete_google_user,
)
from pbdiscordlib import (
    chat_create_channel_for_puzzle,
    chat_announce_round,
    chat_announce_new,
    chat_announce_solved,
    chat_announce_attention,
    chat_say_something,
    chat_announce_move,
)
from secrets import token_hex
from functools import wraps
from flasgger.utils import swag_from
from werkzeug.exceptions import HTTPException, BadRequest, Conflict

# Prometheus multiprocess setup - must be done BEFORE importing prometheus
# This allows metrics to be aggregated across Gunicorn workers
PROMETHEUS_MULTIPROC_DIR = os.environ.get("prometheus_multiproc_dir")
if not PROMETHEUS_MULTIPROC_DIR:
    # Use /dev/shm (RAM-backed) if available, otherwise /tmp
    if os.path.exists("/dev/shm"):
        PROMETHEUS_MULTIPROC_DIR = "/dev/shm/puzzleboss_prometheus"
    else:
        PROMETHEUS_MULTIPROC_DIR = "/tmp/puzzleboss_prometheus"
    os.environ["prometheus_multiproc_dir"] = PROMETHEUS_MULTIPROC_DIR

# Create the directory if it doesn't exist
if not os.path.exists(PROMETHEUS_MULTIPROC_DIR):
    try:
        os.makedirs(PROMETHEUS_MULTIPROC_DIR, exist_ok=True)
        debug_log(3, f"Created prometheus multiproc dir: {PROMETHEUS_MULTIPROC_DIR}")
    except Exception as e:
        debug_log(2, f"Failed to create prometheus multiproc dir: {e}")

# Prometheus metrics - multiprocess mode is enabled via prometheus_multiproc_dir env var
PROMETHEUS_AVAILABLE = False
try:
    from prometheus_flask_exporter import PrometheusMetrics

    PROMETHEUS_AVAILABLE = True
    debug_log(
        3,
        f"prometheus_flask_exporter available (multiproc_dir: {PROMETHEUS_MULTIPROC_DIR})",
    )
except ImportError:
    debug_log(
        3, "prometheus_flask_exporter not installed - /metrics endpoint unavailable"
    )

# LLM query support (via pbllmlib)
from pbllmlib import (
    GEMINI_AVAILABLE,
    normalize_history as llm_normalize_history,
    with_api_reference as llm_with_api_reference,
    process_query as llm_process_query,
)

# Cache support (via pbcachelib)
from pbcachelib import (
    init_cache,
    cache_get,
    cache_set,
    cache_delete,
    invalidate_all_cache,
    ensure_cache_initialized,
    lastact_get,
    lastact_get_all,
    lastact_flush,
    lastact_delete,
    lastact_set_many,
    try_acquire_rebuild_lock,
    blob_generation,
    cache_set_if_current,
    release_rebuild_lock,
    CACHE_KEY,
    CACHE_TTL,
)
import pbcachelib

app = Flask(__name__)
app.url_map.strict_slashes = False  # Allow trailing slashes on all routes
configure_flask_mysql(app)
mysql = MySQL(app)
api = Api(app)
swagger = flasgger.Swagger(app)

# Initialize Prometheus metrics (exposes /metrics endpoint)
# Multiprocess aggregation is handled by prometheus_client when prometheus_multiproc_dir is set
if PROMETHEUS_AVAILABLE:
    try:
        debug_log(3, "Initializing PrometheusMetrics...")
        metrics = PrometheusMetrics(app, group_by_endpoint=True)
        # group_by_endpoint=True uses route templates like /puzzles/<id>
        # instead of actual paths like /puzzles/1, /puzzles/2, etc.
        # This reduces metric cardinality significantly.

        # Add app info label
        metrics.info("puzzleboss_api", "Puzzleboss REST API", version="1.0")
        debug_log(3, "PrometheusMetrics initialized successfully")
    except Exception as e:
        debug_log(0, f"Failed to initialize Prometheus metrics: {e}")
        PROMETHEUS_AVAILABLE = False


# Helper to invalidate cache
def invalidate_cache_with_stats():
    """Invalidate the /all cache. Stats counting happens inside
    invalidate_all_cache (the deletion chokepoint), so all invalidation
    paths are counted, not just pbrest's."""
    invalidate_all_cache(mysql.connection)


# ── Internal helpers ──────────────────────────────────────────────────────

# SQL identifier allowlists: these route parameters are interpolated into
# queries as column names, so each must track its schema (scripts/puzzleboss.sql).

# Columns of the puzzle_view view (GET /puzzles/<id>/<part>).
PUZZLE_VIEW_COLUMNS = frozenset(
    {
        "id",
        "name",
        "status",
        "answer",
        "roundname",
        "round_id",
        "comments",
        "drive_uri",
        "chat_channel_name",
        "chat_channel_id",
        "chat_channel_link",
        "drive_id",
        "puzzle_uri",
        "ismeta",
        "solvers",
        "cursolvers",
        "xyzloc",
        "sheetcount",
        "sheetenabled",
        "tags",
    }
)

# Columns of the round table (GET /rounds/<id>/<part>).
ROUND_COLUMNS = frozenset(
    {"id", "name", "round_uri", "drive_uri", "drive_id", "status", "comments"}
)

# Round columns updatable via POST /rounds/<id>[/<part>] (id excluded).
ROUND_UPDATABLE_COLUMNS = ROUND_COLUMNS - {"id"}

# Solver columns updatable via POST /solvers/<id>[/<part>] (id excluded;
# "puzz" is handled separately before the allowlist check).
SOLVER_UPDATABLE_COLUMNS = frozenset({"name", "fullname", "chat_uid", "chat_name"})

# Privilege columns of the privs table (POST /rbac/<priv>/<uid>).
PRIV_COLUMNS = frozenset({"puzztech", "puzzleboss"})


def _valid_puzzle_uri(uri):
    """Non-empty puzzle URIs must be http(s) — blocks javascript: and
    friends at write time."""
    return not uri or str(uri).lower().startswith(("http://", "https://"))


def admin_token_gated(f):
    """Internal-token gate for admin endpoints (same X-PB-Internal-Token
    mechanism GET /config uses; fail-closed constant-time check in pblib).

    Enforcement is controlled by the ADMIN_TOKEN_ENFORCE config key. Until
    it's "true" the gate only warns (SEV2, with endpoint/user/address) and
    lets the request through — so callers missing the token are discovered
    in logs before enforcement locks them out.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        if not internal_token_valid(request.headers.get("X-PB-Internal-Token")):
            remote_user = request.headers.get("X-Remote-User") or "none"
            detail = (
                f"{request.method} {request.path} without valid internal token "
                f"(X-Remote-User: {remote_user}, remote_addr: {request.remote_addr})"
            )
            if str(configstruct.get("ADMIN_TOKEN_ENFORCE", "false")).lower() == "true":
                debug_log(2, f"admin endpoint REJECTED: {detail}")
                return {"error": "internal token required"}, 403
            debug_log(
                2,
                f"admin endpoint allowed without token (ADMIN_TOKEN_ENFORCE off): {detail}",
            )
        return f(*args, **kwargs)

    return wrapper


def _unsolve_puzzle(id, mypuzzle, source):
    """Take a solved puzzle back to 'Being worked': clear its answer, recheck
    its round if it is a meta, and tell its channel. Reached only by clearing
    the answer, which is how an un-solve is asked for (puzzcord's !unsolved
    does exactly that; the web tier allows it for puzztech only)."""
    name = mypuzzle["puzzle"]["name"]
    debug_log(
        3, f"Puzzle id {id} name {name} UN-SOLVED: answer cleared, status Being worked"
    )
    update_puzzle_part_in_db(id, "answer", None, source)
    update_puzzle_part_in_db(id, "status", "Being worked", source)
    pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)
    if mypuzzle["puzzle"]["ismeta"]:
        check_round_completion(mypuzzle["puzzle"]["round_id"], mysql.connection)
    try:
        chat_say_something(
            mypuzzle["puzzle"]["chat_channel_id"],
            f"**ATTENTION:** {name} has been un-solved; its answer was cleared and it is being worked again",
        )
    except Exception as e:
        debug_log(2, f"Discord un-solve notice failed for {name}, continuing: {e}")


def _cursor():
    """Get a DB connection and cursor."""
    conn = mysql.connection
    return conn, conn.cursor()


def _acting_solver_id():
    """The solver id to record against an activity row for this request.

    The PHP tier sends the authenticated username in X-Remote-User on every
    API call. This tier never authenticates anyone, so the header is not
    trusted for authorization; it is only *recorded*, so the activity log
    says who changed a status or wrote a note. No header (puzzcord,
    bigjimmybot, scripts) or a name that is not a solver means the system
    solver, as before. Never raises: attribution must not fail a write.
    Resolved once per request.
    """
    if "pb_acting_solver_id" in g:
        return g.pb_acting_solver_id
    solver_id = pblib.SYSTEM_SOLVER_ID
    username = (request.headers.get("X-Remote-User") or "").strip()
    if username:
        try:
            _, cursor = _cursor()
            cursor.execute("SELECT id FROM solver WHERE name = %s", (username,))
            row = cursor.fetchone()
            if row:
                solver_id = int(row["id"])
            else:
                debug_log(
                    4,
                    f"X-Remote-User {username!r} is not a solver; activity stays with system",
                )
        except Exception as e:
            debug_log(
                2, f"Could not resolve X-Remote-User {username!r} to a solver: {e}"
            )
            solver_id = pblib.SYSTEM_SOLVER_ID
    g.pb_acting_solver_id = solver_id
    return solver_id


def _read_cursor():
    """Get a DB cursor with READ UNCOMMITTED for read-only queries."""
    conn, cursor = _cursor()
    cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL READ UNCOMMITTED")
    return conn, cursor


def _get_status_names():
    """Get puzzle status names from the DB ENUM definition."""
    conn, cursor = _read_cursor()
    cursor.execute("SHOW COLUMNS FROM puzzle WHERE Field = 'status'")
    row = cursor.fetchone()
    if not row or not row.get("Type", "").startswith("enum("):
        return []
    return [v.strip("'") for v in row["Type"][5:-1].split("','")]


# Periodic config refresh on each request (checks if 60s have passed)
@app.before_request
def periodic_config_refresh():
    maybe_refresh_config()


@app.errorhandler(Exception)
def handle_error(e):
    """Global error handler — returns JSON error responses with traceback."""
    code = 500
    if isinstance(e, HTTPException):
        code = e.code

    error_details = {
        "status": "error",
        "error": str(e),
        "error_type": e.__class__.__name__,
        "traceback": traceback.format_exc(),
    }

    # Log level based on error type:
    # - 4xx client errors (404, 400, etc): SEV3 (info) - not our fault
    # - 5xx server errors: SEV0 (emergency) - something broke
    if code >= 500:
        debug_log(0, f"Server error occurred: {error_details}")
    elif code >= 400:
        debug_log(
            3,
            f"Client error: {code} {e.__class__.__name__} - {request.method} {request.path}",
        )

    return error_details, code


# GET/READ Operations


_HINT_ACTIVE_STATES = "('queued','ready','submitted')"

_HINT_QUERY = (
    """SELECT h.id, h.puzzle_id, h.solver, h.queue_position,
                      h.request_text, h.status, h.created_at, h.answered_at,
                      h.submitted_at, p.name AS puzzle_name
               FROM hint h
               LEFT JOIN puzzle p ON h.puzzle_id = p.id
               WHERE h.status IN """
    + _HINT_ACTIVE_STATES
    + """
               ORDER BY h.queue_position ASC"""
)

# Answered hints stay in the table (answering only changes the status), so the
# history is there to show. Newest first, capped: a hunt has dozens, not thousands.
_HINT_HISTORY_QUERY = """SELECT h.id, h.puzzle_id, h.solver, h.queue_position,
                      h.request_text, h.status, h.created_at, h.answered_at,
                      h.submitted_at, p.name AS puzzle_name
               FROM hint h
               LEFT JOIN puzzle p ON h.puzzle_id = p.id
               WHERE h.status = 'answered'
               ORDER BY h.answered_at DESC, h.id DESC
               LIMIT 200"""


def _format_hint_row(row):
    """Format a hint database row into a JSON-safe dict."""
    return {
        "id": row["id"],
        "puzzle_id": row["puzzle_id"],
        "puzzle_name": row["puzzle_name"],
        "solver": row["solver"],
        "queue_position": row["queue_position"],
        "request_text": row["request_text"],
        "status": row["status"],
        "created_at": (
            row["created_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
            if row["created_at"]
            else None
        ),
        "answered_at": (
            row["answered_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
            if row["answered_at"]
            else None
        ),
        "submitted_at": (
            row["submitted_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
            if row.get("submitted_at")
            else None
        ),
    }


def _promote_top_hint(cursor):
    """If the hint at position 1 is 'queued', auto-promote it to 'ready'.
    Does nothing if the top hint is already 'ready' or 'submitted'."""
    cursor.execute(
        "SELECT id, status FROM hint WHERE queue_position = 1 AND status IN ('queued','ready','submitted')"
    )
    top = cursor.fetchone()
    if top and top["status"] == "queued":
        cursor.execute("UPDATE hint SET status = 'ready' WHERE id = %s", (top["id"],))
        debug_log(3, f"Auto-promoted hint {top['id']} to 'ready'")


def _get_all_from_db():
    """Internal function to fetch all rounds/puzzles from database."""
    debug_log(4, "fetching all from database")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT * from puzzle_view")
        puzzle_view = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception in querying puzzle_view") from e

    all_puzzles = {}
    for puzzle in puzzle_view:
        all_puzzles[puzzle["id"]] = puzzle

    # Note: lastact is NOT part of this blob. It changes on every activity
    # write, so it lives in the write-through Redis hash and gets attached
    # fresh per request in _attach_lastact().

    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT * from round_view")
        round_view = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception in querying round_view") from e

    def is_int(val):
        try:
            int(val)
            return True
        except Exception:
            return False

    rounds = []
    for round in round_view:
        if "puzzles" in round and round["puzzles"]:
            round["puzzles"] = [
                all_puzzles[int(id)]
                for id in round["puzzles"].split(",")
                if is_int(id) and int(id) in all_puzzles
            ]
        else:
            round["puzzles"] = []
        rounds.append(round)

    try:
        conn, cursor = _read_cursor()
        cursor.execute(_HINT_QUERY)
        hint_rows = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception in querying hint table") from e

    hints = [_format_hint_row(row) for row in hint_rows]

    return {"rounds": rounds, "hints": hints}


def _get_lastact_map():
    """Return {puzzle_id (int): latest activity row} for all puzzles.

    Prefers the write-through Redis hash (O(1), always current — updated by
    pblib.log_activity on every activity insert). Falls back to the indexed
    GROUP BY when Redis is down or the hash is empty (cold start after a
    flush), backfilling the hash from the result.
    """
    lastact = lastact_get_all()
    if lastact:
        return lastact

    # Redis down (None) or hash empty ({}) — build from the database.
    # Cheap: loose index scan over idx_puzzle_time, ~1ms per 275 puzzles.
    rows = {}
    try:
        conn, cursor = _read_cursor()
        cursor.execute("""
            SELECT a.*
            FROM activity a
            INNER JOIN (
                SELECT puzzle_id, MAX(time) AS max_time
                FROM activity
                GROUP BY puzzle_id
            ) latest ON a.puzzle_id = latest.puzzle_id
                    AND a.time = latest.max_time
            ORDER BY a.id DESC
            """)
        for row in cursor.fetchall():
            pid = row["puzzle_id"]
            # ORDER BY a.id DESC means the first row per puzzle_id is the
            # most recent; skip subsequent rows for the same puzzle.
            if pid not in rows:
                rows[pid] = pblib.serialize_activity(row)
    except Exception as e:
        debug_log(2, f"Failed to fetch lastact map from DB: {e}")
        return {}

    if lastact == {}:
        # Redis is up but the hash is empty — backfill so subsequent
        # requests are O(1) again.
        lastact_set_many(rows)
    return rows


def _attach_lastact(data):
    """Graft current lastact onto every puzzle in an /all response dict."""
    lastact = _get_lastact_map()
    for rnd in data.get("rounds", []):
        for puzzle in rnd.get("puzzles", []):
            puzzle["lastact"] = lastact.get(puzzle["id"])
    return data


def _get_all_with_cache():
    """Get all rounds/puzzles plus current lastact per puzzle.

    The blob (structural data) comes from cache when warm — it carries a 15s
    TTL and is invalidated only on structural changes. lastact is attached
    fresh from the write-through hash on every request, so it is current
    regardless of the blob's age.
    """
    debug_log(5, "start")

    # Lazy cache init on first request per worker. Guard mysql.connection
    # access so it is only evaluated when initialization is actually needed —
    # accessing mysql.connection triggers a new SSL MySQL connection (~40ms)
    # even if ensure_cache_initialized would return immediately, because
    # Python evaluates arguments before calling the function.
    if not pbcachelib._cache_initialized:
        ensure_cache_initialized(mysql.connection)

    if pbcachelib.rc is not None:
        cached = cache_get(CACHE_KEY)
        if cached:
            debug_log(5, "cache hit")
            _count_cache("cache_hits_total")
            return _attach_lastact(json.loads(cached))
        debug_log(5, "cache miss")
        _count_cache("cache_misses_total")

    # Cache miss (or cache disabled): rebuild from the database. The lock
    # makes one worker rebuild-and-cache; concurrent missers serve straight
    # from the DB without caching, instead of stampeding redundant rebuilds.
    # Note the invalidation counter BEFORE reading the database: if a write
    # lands and invalidates while we read, our result is stale and
    # cache_set_if_current will refuse to store it.
    generation = blob_generation()
    got_lock = try_acquire_rebuild_lock()
    if pbcachelib.rc is not None and not got_lock:
        # Another worker is rebuilding; we serve from DB without caching.
        debug_log(3, "rebuild lock contended — serving /all from DB without caching")
        _count_cache("cache_rebuild_lock_contentions_total")
    data = _get_all_from_db()
    if pbcachelib.rc is not None and got_lock:
        try:
            cache_set_if_current(CACHE_KEY, json.dumps(data), generation, ttl=CACHE_TTL)
        finally:
            release_rebuild_lock()

    return _attach_lastact(data)


def _count_cache(stat):
    """Increment a cache botstat without raising. /all is the hot path, so a
    counter failure must never affect the response.

    Uses the request's mysql.connection. The parallel pbcachelib._incr helper
    does the same thing but opens its own connection — that split is forced
    because pbcachelib runs on paths without a Flask request context (e.g.
    bigjimmybot's write-through), where mysql.connection is unavailable."""
    try:
        increment_botstat(stat, mysql.connection)
    except Exception as e:
        debug_log(3, f"failed to increment {stat}: {e}")


@app.route("/all", endpoint="all", methods=["GET"])
@swag_from("swag/getall.yaml", endpoint="all", methods=["GET"])
def get_all_all():
    """Get all rounds and puzzles (uses cache if available)."""
    return _get_all_with_cache()


@app.route("/allcached", endpoint="allcached", methods=["GET"])
@swag_from("swag/getallcached.yaml", endpoint="allcached", methods=["GET"])
def get_all_cached():
    """Get all rounds and puzzles (uses cache if available). Alias for /all."""
    return _get_all_with_cache()


@app.route("/huntinfo", endpoint="huntinfo", methods=["GET"])
@swag_from("swag/gethuntinfo.yaml", endpoint="huntinfo", methods=["GET"])
def get_hunt_info():
    """Get static hunt info: config, statuses, and tags - for reducing HTTP round-trips"""
    debug_log(5, "start")
    result = {"status": "ok"}

    conn, cursor = _read_cursor()

    # Config — always redacted: /huntinfo is fetched by every page load and
    # shipped to every solver's browser; nothing in the UI consumes secret
    # values. Privileged consumers use GET /config with the internal token.
    # Redaction honors the config.secret flag (authority) plus the name
    # heuristic (fallback).
    try:
        config_map, flagged = _fetch_config_with_flags(cursor)
        result["config"] = redact_config(config_map, flagged)
    except Exception as e:
        debug_log(2, f"Could not fetch config: {e}")
        result["config"] = {}

    # Statuses - return rich objects with metadata
    try:
        # Get status names from DB ENUM
        status_names = _get_status_names()

        # Parse metadata from config
        status_metadata = {}
        try:
            metadata_json = configstruct.get("STATUS_METADATA", "[]")
            metadata_list = json.loads(metadata_json)
            status_metadata = {item["name"]: item for item in metadata_list}
        except Exception as e:
            debug_log(2, f"Could not parse STATUS_METADATA: {e}")

        # Build rich status objects
        status_list = []
        for status_name in status_names:
            if status_name in status_metadata:
                meta = status_metadata[status_name]
                status_list.append(
                    {
                        "name": status_name,
                        "emoji": meta.get("emoji", "❓"),
                        "text": meta.get("text", status_name[0]),
                        "order": meta.get("order", 50),
                    }
                )
            else:
                # Fallback for statuses without metadata
                status_list.append(
                    {
                        "name": status_name,
                        "emoji": "❓",
                        "text": status_name[0] if status_name else "?",
                        "order": 50,
                    }
                )

        # Sort by display order
        status_list.sort(key=lambda x: x["order"])
        result["statuses"] = status_list
    except Exception as e:
        debug_log(2, f"Could not fetch statuses: {e}")
        result["statuses"] = []

    # Tags
    try:
        cursor.execute("SELECT id, name FROM tag ORDER BY name")
        result["tags"] = cursor.fetchall()
    except Exception as e:
        debug_log(2, f"Could not fetch tags: {e}")
        result["tags"] = []

    return result


@app.route("/puzzles", endpoint="puzzles", methods=["GET"])
@swag_from("swag/getpuzzles.yaml", endpoint="puzzles", methods=["GET"])
def get_all_puzzles():
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id, name from puzzle")
        puzzlist = cursor.fetchall()
    except IndexError:
        raise Exception("Exception in fetching all puzzles from database")

    debug_log(4, "listed all puzzles")
    return {
        "status": "ok",
        "puzzles": puzzlist,
    }


def get_puzzles_by_tag_id(tag_id):
    """Get all puzzles with a specific tag ID. Reusable helper function."""
    debug_log(4, f"start with tag_id: {tag_id}")
    conn, cursor = _read_cursor()

    # Use MEMBER OF() to leverage the multi-valued JSON index
    # Return full puzzle data from puzzle_view to avoid N+1 queries on client
    cursor.execute(
        """SELECT pv.* FROM puzzle_view pv
           JOIN puzzle p ON p.id = pv.id
           WHERE %s MEMBER OF(p.tags)""",
        (tag_id,),
    )
    puzzlist = cursor.fetchall()

    debug_log(4, f"found {len(puzzlist)} puzzles with tag_id {tag_id}")
    return puzzlist


def get_tag_id_by_name(tag_name):
    """Get tag ID by name (case-insensitive). Returns None if not found."""
    debug_log(4, f"start with tag_name: {tag_name}")
    conn, cursor = _read_cursor()
    cursor.execute("SELECT id FROM tag WHERE LOWER(name) = LOWER(%s)", (tag_name,))
    tag_row = cursor.fetchone()
    if not tag_row:
        debug_log(4, f"tag '{tag_name}' not found")
        return None
    return tag_row["id"]


@app.route("/search", endpoint="search", methods=["GET"])
@swag_from("swag/getsearch.yaml", endpoint="search", methods=["GET"])
def search_puzzles():
    """Search puzzles by tag name or tag ID"""
    debug_log(4, "start")

    tag_name = request.args.get("tag")
    tag_id = request.args.get("tag_id")

    if not tag_name and not tag_id:
        return {
            "status": "error",
            "error": "Must provide 'tag' or 'tag_id' parameter",
        }, 400

    try:
        # If tag name provided, look up the tag_id first
        if tag_name:
            tag_id = get_tag_id_by_name(tag_name)
            if tag_id is None:
                return {"status": "ok", "puzzles": []}
        else:
            # Validate tag_id is an integer
            try:
                tag_id = int(tag_id)
            except (ValueError, TypeError):
                return {"status": "error", "error": "tag_id must be an integer"}, 400

            # Verify the tag exists
            conn, cursor = _read_cursor()
            cursor.execute("SELECT id FROM tag WHERE id = %s", (tag_id,))
            if not cursor.fetchone():
                debug_log(4, f"tag_id {tag_id} not found")
                return {"status": "ok", "puzzles": []}

        puzzlist = get_puzzles_by_tag_id(tag_id)
        return {
            "status": "ok",
            "puzzles": puzzlist,
        }

    except Exception as e:
        debug_log(1, f"Error searching puzzles: {e}")
        raise Exception(f"Exception searching puzzles: {e}")


@app.route("/rbac/<priv>/<uid>", endpoint="rbac_priv_uid", methods=["GET"])
@swag_from("swag/getrbacprivuid.yaml", endpoint="rbac_priv_uid", methods=["GET"])
def check_priv(priv, uid):
    debug_log(4, f"start. priv: {priv}, uid: {uid}")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT * FROM privs WHERE uid = %s", (uid,))
        rv = cursor.fetchone()
    except Exception:
        raise Exception("Exception querying database for privs)")

    debug_log(4, f"in database user {uid} ACL is {rv}")

    # Build dict of all privs for this user (the query already fetched them all)
    all_privs = {}
    if rv is not None:
        for key in rv:
            if key != "uid":
                all_privs[key] = rv[key] == "YES"

    try:
        allowed = all_privs.get(priv, False)
    except Exception as e:
        raise Exception(
            f"Exception in reading priv {priv} from user {uid} ACL. No such priv?"
        ) from e

    return {
        "status": "ok",
        "allowed": allowed,
        "all_privs": all_privs,
    }


@app.route("/puzzles/<id>", endpoint="puzzle_id", methods=["GET"])
@swag_from("swag/getpuzzleid.yaml", endpoint="puzzle_id", methods=["GET"])
def get_one_puzzle(id):
    debug_log(4, f"start. id: {id}")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT * from puzzle_view where id = %s", (id,))
        puzzle = cursor.fetchone()
    except Exception as e:
        raise Exception(f"Exception in fetching puzzle {id} from database") from e

    if puzzle is None:
        return {"status": "error", "error": f"Puzzle {id} not found"}, 404

    debug_log(5, f"fetched puzzle {id}: {puzzle}")

    # lastact: write-through Redis hash first (O(1), always current); DB
    # fallback when Redis is down or the puzzle has no entry yet. Time is
    # ISO 8601 in both paths.
    if not pbcachelib._cache_initialized:
        ensure_cache_initialized(mysql.connection)
    lastact = lastact_get(id)
    if lastact is None:
        lastact = pblib.serialize_activity(get_last_activity_for_puzzle(id))

    return {
        "status": "ok",
        "puzzle": puzzle,
        "lastact": lastact,
    }


@app.route("/puzzles/<id>/<part>", endpoint="puzzle_part", methods=["GET"])
@swag_from("swag/getpuzzlepart.yaml", endpoint="puzzle_part", methods=["GET"])
def get_puzzle_part(id, part):
    debug_log(4, f"start. id: {id}, part: {part}")
    if part == "lastact":
        # Write-through hash first; DB fallback (ISO time in both paths).
        if not pbcachelib._cache_initialized:
            ensure_cache_initialized(mysql.connection)
        rv = lastact_get(id)
        if rv is None:
            rv = pblib.serialize_activity(get_last_activity_for_puzzle(id))
    elif part == "lastsheetact":
        rv = get_last_sheet_activity_for_puzzle(id)
    elif part not in PUZZLE_VIEW_COLUMNS:
        return {"error": f"Invalid puzzle part: {part}"}, 400
    else:
        try:
            conn, cursor = _read_cursor()
            cursor.execute(
                f"SELECT {part} from puzzle_view where id = %s LIMIT 1", (id,)
            )
            rv = cursor.fetchone()[part]
        except TypeError:
            raise Exception(f"Puzzle {id} not found in database")
        except Exception as e:
            raise Exception(
                f"Exception in fetching {part} part for puzzle {id} from database"
            ) from e

    debug_log(4, f"fetched puzzle part {part} for {id}")
    return {"status": "ok", "puzzle": {"id": int(id), part: rv}}


@app.route("/puzzles/<id>/activity", endpoint="puzzle_activity", methods=["GET"])
@swag_from("swag/getpuzzleactivity.yaml", endpoint="puzzle_activity", methods=["GET"])
def get_puzzle_activity(id):
    """Get all activity for a specific puzzle."""
    debug_log(4, f"start. id: {id}")

    # Check if puzzle exists
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id FROM puzzle WHERE id = %s", (id,))
        if not cursor.fetchone():
            raise Exception(f"Puzzle {id} not found")
    except Exception as e:
        raise Exception(f"Puzzle {id} not found in database")

    # Fetch all activity for this puzzle
    try:
        cursor.execute(
            """
            SELECT id, time, solver_id, puzzle_id, source, type, uri, source_version
            FROM activity
            WHERE puzzle_id = %s
            ORDER BY time DESC
            """,
            (id,),
        )
        activities = cursor.fetchall()
    except Exception as e:
        raise Exception(f"Exception fetching activity for puzzle {id}: {e}")

    debug_log(4, f"fetched {len(activities)} activity entries for puzzle {id}")
    return {
        "status": "ok",
        "puzzle_id": int(id),
        "activity": activities,
    }


@app.route("/rounds", endpoint="rounds", methods=["GET"])
@swag_from("swag/getrounds.yaml", endpoint="rounds", methods=["GET"])
def get_all_rounds():
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id, name from round")
        roundlist = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception in fetching all rounds from database") from e

    debug_log(4, "listed all rounds")
    return {
        "status": "ok",
        "rounds": roundlist,
    }


@app.route("/rounds/<id>", endpoint="round_id", methods=["GET"])
@swag_from("swag/getroundid.yaml", endpoint="round_id", methods=["GET"])
def get_one_round(id):
    debug_log(4, f"start. id: {id}")
    try:
        conn, cursor = _read_cursor()
        cursor.execute(
            """
            SELECT r.id, r.name, r.round_uri, r.drive_uri, r.drive_id, r.status, r.comments,
                   GROUP_CONCAT(p.id) as puzzles
            FROM round r
            LEFT JOIN puzzle p ON p.round_id = r.id
            WHERE r.id = %s
            GROUP BY r.id
        """,
            (id,),
        )
        round = cursor.fetchone()
        if not round:
            raise Exception(f"Round {id} not found in database")

        # Convert puzzles string to list of puzzle objects
        puzzle_ids = round["puzzles"].split(",") if round["puzzles"] else []
        puzzles = []
        for pid in puzzle_ids:
            if pid:  # Skip empty strings
                puzzles.append(get_one_puzzle(pid)["puzzle"])
        round["puzzles"] = puzzles
    except Exception as e:
        raise Exception(f"Exception in fetching round {id} from database") from e

    debug_log(4, f"fetched round {id}")
    return {
        "status": "ok",
        "round": round,
    }


@app.route("/rounds/<id>/<part>", endpoint="round_part", methods=["GET"])
@swag_from("swag/getroundpart.yaml", endpoint="round_part", methods=["GET"])
def get_round_part(id, part):
    debug_log(4, f"start. id: {id}, part: {part}")
    if part not in ROUND_COLUMNS:
        return {"error": f"Invalid round part: {part}"}, 400
    try:
        conn, cursor = _read_cursor()
        # Use round table directly instead of round_view to get status
        cursor.execute(f"SELECT {part} from round where id = %s", (id,))
        answer = cursor.fetchone()
        if not answer:
            raise Exception(f"Round {id} not found in database")
        answer = answer[part]
    except TypeError:
        raise Exception(f"Round {id} not found in database")
    except Exception as e:
        raise Exception(
            f"Exception in fetching {part} part for round {id} from database"
        ) from e

    if part == "puzzles":
        answer = get_puzzles_from_list(answer)

    debug_log(4, f"fetched round part {part} for {id}")
    return {"status": "ok", "round": {"id": int(id), part: answer}}


@app.route("/solvers", endpoint="solvers", methods=["GET"])
@swag_from("swag/getsolvers.yaml", endpoint="solvers", methods=["GET"])
def get_all_solvers():
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id, name, fullname, chat_uid, chat_name from solver")
        solvers = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception in fetching all solvers from database") from e

    debug_log(4, "listed all solvers")
    return {"status": "ok", "solvers": solvers}


@app.route("/solvers/<id>", endpoint="solver_id", methods=["GET"])
@swag_from("swag/getsolverid.yaml", endpoint="solver_id", methods=["GET"])
def get_one_solver(id):
    debug_log(4, f"start. id: {id}")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT * from solver_view where id = %s", (id,))
        solver = cursor.fetchone()
        if solver is None:
            raise Exception(f"Solver {id} not found in database")
    except IndexError:
        raise Exception(f"Solver {id} not found in database")
    except Exception as e:
        raise Exception(f"Exception in fetching solver {id} from database") from e

    solver["lastact"] = get_last_activity_for_solver(id)
    debug_log(4, f"fetched solver {id}")
    return {
        "status": "ok",
        "solver": solver,
    }


@app.route("/solvers/byname/<name>", endpoint="solver_byname", methods=["GET"])
@swag_from("swag/getsolverbyname.yaml", endpoint="solver_byname", methods=["GET"])
def get_solver_by_name(name):
    """Get solver by username - more efficient than fetching all solvers"""
    debug_log(4, f"start. name: {name}")
    try:
        conn, cursor = _read_cursor()
        solver = pblib.get_solver_by_name_from_db(name, conn)
        if solver is None:
            return {"status": "error", "error": f"Solver '{name}' not found"}, 404
    except Exception as e:
        raise Exception(f"Exception in fetching solver '{name}' from database: {e}")

    debug_log(4, f"fetched solver by name: {name}")
    return {
        "status": "ok",
        "solver": solver,
    }


@app.route("/solvers/<id>/activity", endpoint="solver_activity", methods=["GET"])
@swag_from("swag/getsolveractivity.yaml", endpoint="solver_activity", methods=["GET"])
def get_solver_activity(id):
    """Get all activity for a specific solver."""
    debug_log(4, f"start. id: {id}")

    # Check if solver exists
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id FROM solver WHERE id = %s", (id,))
        if not cursor.fetchone():
            raise Exception(f"Solver {id} not found")
    except Exception as e:
        raise Exception(f"Solver {id} not found in database")

    # Fetch all activity for this solver
    try:
        cursor.execute(
            """
            SELECT id, time, solver_id, puzzle_id, source, type, uri, source_version
            FROM activity
            WHERE solver_id = %s
            ORDER BY time DESC
            """,
            (id,),
        )
        activities = cursor.fetchall()
    except Exception as e:
        raise Exception(f"Exception fetching activity for solver {id}: {e}")

    debug_log(4, f"fetched {len(activities)} activity entries for solver {id}")
    return {
        "status": "ok",
        "solver_id": int(id),
        "activity": activities,
    }


def _solver_exists(identifier):
    """
    Internal check if solver exists. Returns True/False.
    Accepts either an integer id or a string username.
    Does not raise exceptions or log errors for missing solvers.
    """
    try:
        conn, cursor = _read_cursor()
        return pblib.solver_exists(identifier, conn)
    except Exception as e:
        debug_log(1, f"Error checking solver existence for {identifier}: {e}")
        return False


def _update_single_solver_part(id, part, value, source="puzzleboss"):
    """
    Internal helper to update a single solver part.
    Returns the updated value.
    Raises Exception on error.
    """
    # Special handling for puzzle assignment
    # Validation (puzzle exists, not solved, solver exists) and activity logging
    # are handled inside assign/unassign_solver_to_puzzle() in pblib.
    if part == "puzz":
        if value:
            debug_log(4, f"trying to assign solver {id} to puzzle {value}")
            assign_solver_to_puzzle(value, id, mysql.connection, source)
        else:
            # Puzz is empty, so this is a de-assignment
            # Find the puzzle the solver is currently assigned to
            conn, cursor = _cursor()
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
                (int(id),),
            )
            current_puzzle = cursor.fetchone()
            if current_puzzle:
                unassign_solver_from_puzzle(
                    current_puzzle["id"], id, mysql.connection, source
                )

        debug_log(3, f"solver {id} puzz updated to {value}")
        return value

    # part is interpolated as a SQL identifier — allowlist it.
    if part not in SOLVER_UPDATABLE_COLUMNS:
        raise BadRequest(f"Invalid solver part: {part}")
    try:
        conn, cursor = _cursor()
        cursor.execute(f"UPDATE solver SET {part} = %s WHERE id = %s", (value, id))
        conn.commit()
    except Exception as e:
        raise Exception(f"Exception in modifying {part} of solver {id}: {e}")

    debug_log(3, f"solver {id} {part} updated in database")
    return value


@app.route("/solvers/<id>", endpoint="post_solver_id", methods=["POST"])
@swag_from("swag/postsolver.yaml", endpoint="post_solver_id", methods=["POST"])
def update_solver_multi(id):
    """Update multiple solver parts in a single call."""
    debug_log(4, f"start. id: {id}")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")

    if not data or not isinstance(data, dict):
        raise Exception("Expected JSON object with solver parts to update")

    # Check if this is a legit solver
    mysolver = get_one_solver(id)
    debug_log(5, f"return value from get_one_solver {id} is {mysolver}")
    if "status" not in mysolver or mysolver["status"] != "ok":
        raise Exception(f"Error looking up solver {id}")

    # Get source for activity logging if provided
    source = data.pop("source", "puzzleboss") if "source" in data else "puzzleboss"

    updated_parts = {}
    for part, value in data.items():
        updated_value = _update_single_solver_part(id, part, value, source)
        updated_parts[part] = updated_value

    return {"status": "ok", "solver": {"id": int(id), **updated_parts}}


@app.route("/solvers/<id>/<part>", endpoint="post_solver_part", methods=["POST"])
@swag_from("swag/putsolverpart.yaml", endpoint="post_solver_part", methods=["POST"])
def update_solver_part(id, part):
    """Update a single solver part."""
    debug_log(4, f"start. id: {id}, part: {part}")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
        value = data[part]
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception(f"Expected {part} field missing")

    # Check if this is a legit solver
    mysolver = get_one_solver(id)
    debug_log(5, f"return value from get_one_solver {id} is {mysolver}")
    if "status" not in mysolver or mysolver["status"] != "ok":
        raise Exception(f"Error looking up solver {id}")

    # Get source for activity logging if provided
    source = data.get("source", "puzzleboss")

    updated_value = _update_single_solver_part(id, part, value, source)

    return {"status": "ok", "solver": {"id": int(id), part: updated_value}}


def _fetch_config_with_flags(cursor):
    """Fetch the config table as (config_map, flagged_key_set).

    flagged_key_set holds keys whose `secret` column is 1 — the authoritative
    secrecy signal (the name heuristic in pblib backstops it). Falls back to
    an empty flag set on pre-migration databases missing the column, so the
    API stays up to serve POST /migrate/add_config_secret_flag.
    """
    try:
        cursor.execute("SELECT `key`, `val`, `secret` FROM config")
        rows = cursor.fetchall()
        config_map = {row["key"]: row["val"] for row in rows}
        flagged = {row["key"] for row in rows if row.get("secret")}
    except MySQLdb.OperationalError as e:
        if e.args and e.args[0] == 1054:  # Unknown column 'secret'
            debug_log(
                2,
                "config.secret column missing — run migration "
                "add_config_secret_flag (heuristic-only redaction until then)",
            )
            cursor.execute("SELECT `key`, `val` FROM config")
            rows = cursor.fetchall()
            config_map = {row["key"]: row["val"] for row in rows}
            flagged = set()
        else:
            raise

    # ALLOW_USERNAME_OVERRIDE is deploy-time only: the frontend reads it from
    # /config and /huntinfo, so serve the puzzleboss.yaml value here — a DB
    # config-table row for it never takes effect (refresh_config ignores it too).
    config_map["ALLOW_USERNAME_OVERRIDE"] = pblib.yaml_allow_username_override()
    return config_map, flagged


@app.route("/config", endpoint="getconfig", methods=["GET"])
@swag_from("swag/getconfig.yaml", endpoint="getconfig", methods=["GET"])
def get_config():
    debug_log(5, "start")
    try:
        conn, cursor = _read_cursor()
        config, flagged = _fetch_config_with_flags(cursor)
    except TypeError:
        raise Exception("Exception fetching config info from database")

    # Shared classification (flag OR heuristic), exposed so clients (the
    # config.php admin page) mask exactly what the server would redact.
    secret_keys = secret_config_keys(config, flagged)

    # Secrets are redacted unless the caller presents the internal token
    # (trusted server-side tier: config.php admin page, account signup,
    # pbmail_inbox). See pblib redact_config / internal_token_valid.
    if internal_token_valid(request.headers.get("X-PB-Internal-Token")):
        remote_user = request.headers.get("X-Remote-User", "unknown")
        debug_log(3, f"unredacted config read via internal token (user: {remote_user})")
    else:
        config = redact_config(config, flagged)

    debug_log(5, "fetched all configuration values from database")
    return {"status": "ok", "config": config, "secret_keys": secret_keys}


# POST/WRITE Operations


@app.route("/config", endpoint="putconfig", methods=["POST"])
@swag_from("swag/putconfig.yaml", endpoint="putconfig", methods=["POST"])
@admin_token_gated
def put_config():
    """Upsert a config value and/or its secret flag.

    Body: {"cfgkey": ..., "cfgval": ..., "secret": bool}. cfgval and secret
    are each optional but at least one is required. Omitting secret preserves
    the existing flag (so legacy value-only writers never unflag a secret);
    secret-only requests update the flag of an existing key without touching
    its value.
    """
    debug_log(4, "start")
    try:
        data = request.get_json()
        mykey = data["cfgkey"]
        myval = data.get("cfgval")
        mysecret = data.get("secret")
        if myval is None and mysecret is None:
            raise Exception("must supply cfgval and/or secret")
        if mysecret is not None and not isinstance(mysecret, bool):
            raise Exception("secret field must be a JSON boolean")
    except Exception as e:
        raise Exception(f"Exception Interpreting input data for config change: {e}")
    conn, cursor = _cursor()
    # Redact the value from this log line if the request flags it OR the key
    # is already secret (stored flag or name heuristic). Value-only writes
    # omit the flag, and they are how existing secrets get rotated.
    if mysecret or _config_key_is_secret(cursor, mykey):
        logval = "<redacted>"
    else:
        logval = myval
    debug_log(3, f"Config change attempt. key {mykey} val {logval} secret {mysecret}")
    if myval is None:
        # Flag-only update: never creates a key (there'd be no value)
        cursor.execute(
            "UPDATE config SET `secret`=%s WHERE `key`=%s",
            (1 if mysecret else 0, mykey),
        )
        if cursor.rowcount == 0 and not _config_key_exists(cursor, mykey):
            raise Exception(f"Config key {mykey} not found for secret-flag update")
    elif mysecret is None:
        # Value-only update: existing secret flag is preserved
        cursor.execute(
            "INSERT INTO config (`key`, `val`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `val`=%s",
            (mykey, myval, myval),
        )
    else:
        cursor.execute(
            "INSERT INTO config (`key`, `val`, `secret`) VALUES (%s, %s, %s) "
            "ON DUPLICATE KEY UPDATE `val`=%s, `secret`=%s",
            (mykey, myval, 1 if mysecret else 0, myval, 1 if mysecret else 0),
        )
    conn.commit()

    debug_log(2, f"Config value {mykey} changed successfully")
    return {"status": "ok"}


def _config_key_exists(cursor, key):
    """True if a config key exists (UPDATE rowcount is 0 for no-op updates too)."""
    cursor.execute("SELECT 1 FROM config WHERE `key`=%s", (key,))
    return cursor.fetchone() is not None


def _config_key_is_secret(cursor, key):
    """True if a config key is secret by its stored flag or the name heuristic.

    Only used to decide whether a value may be logged, so a failed flag
    lookup fails closed. A pre-migration database without the `secret`
    column falls back to the heuristic alone.
    """
    if pblib.is_secret_config_key(key):
        return True
    try:
        cursor.execute("SELECT `secret` FROM config WHERE `key`=%s", (key,))
        row = cursor.fetchone()
    except MySQLdb.OperationalError as e:
        if e.args and e.args[0] == 1054:  # Unknown column 'secret'
            return False
        return True
    return bool(row and row.get("secret"))


@app.route("/botstats", endpoint="getbotstats", methods=["GET"])
@swag_from("swag/getbotstats.yaml", endpoint="getbotstats", methods=["GET"])
def get_botstats():
    """Get all bot statistics"""
    debug_log(5, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT `key`, `val`, `updated` FROM botstats")
        rows = cursor.fetchall()
        botstats = {}
        for row in rows:
            botstats[row["key"]] = {
                "val": row["val"],
                "updated": (
                    row["updated"].strftime("%Y-%m-%dT%H:%M:%SZ")
                    if row["updated"]
                    else None
                ),
            }
    except Exception as e:
        raise Exception(f"Exception fetching botstats from database: {e}")

    debug_log(5, "fetched all botstats from database")
    return {"status": "ok", "botstats": botstats}


@app.route("/botstats", endpoint="putbotstats", methods=["POST"])
@swag_from("swag/putbotstats.yaml", endpoint="putbotstats", methods=["POST"])
def put_botstats():
    """Update multiple bot statistics in a single call"""
    debug_log(4, "start batch botstats update")
    try:
        data = request.get_json()

        # Support both array format and object/dict format
        stats_to_update = []

        if isinstance(data, list):
            # Array format: [{"key": "k1", "val": "v1"}, {"key": "k2", "val": "v2"}]
            for item in data:
                if not isinstance(item, dict) or "key" not in item or "val" not in item:
                    raise Exception(
                        "Each item in array must be an object with 'key' and 'val' properties"
                    )
                stats_to_update.append((item["key"], item["val"]))
        elif isinstance(data, dict):
            # Object/dict format: {"k1": "v1", "k2": "v2"}
            for key, val in data.items():
                stats_to_update.append((key, val))
        else:
            raise Exception("Input must be either an array of objects or a dictionary")

        if not stats_to_update:
            raise Exception("No statistics provided for update")

        debug_log(4, f"Updating {len(stats_to_update)} botstats")

    except Exception as e:
        raise Exception(
            f"Exception interpreting input data for batch botstat update: {e}"
        )

    conn, cursor = _cursor()

    # Update all stats in a single transaction
    for key, val in stats_to_update:
        cursor.execute(
            "INSERT INTO botstats (`key`, `val`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `val`=%s",
            (key, val, val),
        )
        debug_log(5, f"Updated botstat: key={key} val={val}")

    conn.commit()

    debug_log(4, f"Successfully updated {len(stats_to_update)} botstats")
    return {"status": "ok", "updated": len(stats_to_update)}


@app.route("/botstats/<key>", endpoint="putbotstat", methods=["POST"])
@swag_from("swag/putbotstat.yaml", endpoint="putbotstat", methods=["POST"])
def put_botstat(key):
    """Update a single bot statistic"""
    debug_log(4, f"start with key: {key}")
    try:
        data = request.get_json()
        myval = data["val"]
        debug_log(4, f"Botstat update: key={key} val={myval}")
    except Exception as e:
        raise Exception(f"Exception interpreting input data for botstat update: {e}")

    conn, cursor = _cursor()
    pblib.update_botstat(key, myval, conn)

    debug_log(4, f"Botstat {key} updated successfully to {myval}")
    return {"status": "ok"}


# Tag endpoints


@app.route("/statuses", endpoint="getstatuses", methods=["GET"])
@swag_from("swag/getstatuses.yaml", endpoint="getstatuses", methods=["GET"])
def get_statuses():
    """Get all available puzzle statuses from database schema"""
    debug_log(5, "start")
    statuses = _get_status_names()
    if not statuses:
        raise Exception("Could not find status column in puzzle table")
    debug_log(5, f"fetched {len(statuses)} statuses from database")
    return {"status": "ok", "statuses": statuses}


@app.route("/tags", endpoint="gettags", methods=["GET"])
@swag_from("swag/gettags.yaml", endpoint="gettags", methods=["GET"])
def get_tags():
    """Get all tags"""
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id, name, created_at FROM tag ORDER BY name")
        rows = cursor.fetchall()
        tags = []
        for row in rows:
            tags.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "created_at": (
                        row["created_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
                        if row["created_at"]
                        else None
                    ),
                }
            )
    except Exception as e:
        raise Exception(f"Exception fetching tags from database: {e}")

    debug_log(4, f"fetched {len(tags)} tags from database")
    return {"status": "ok", "tags": tags}


@app.route("/tags/<tag>", endpoint="gettag", methods=["GET"])
@swag_from("swag/gettag.yaml", endpoint="gettag", methods=["GET"])
def get_tag(tag):
    """Get a single tag by name"""
    debug_log(4, f"start with tag: {tag}")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id, name, created_at FROM tag WHERE name = %s", (tag,))
        row = cursor.fetchone()
        if row is None:
            debug_log(4, f"Tag {tag} not found")
            return {"status": "error", "error": f"Tag {tag} not found"}, 404
        tag_data = {
            "id": row["id"],
            "name": row["name"],
            "created_at": (
                row["created_at"].strftime("%Y-%m-%dT%H:%M:%SZ")
                if row["created_at"]
                else None
            ),
        }
    except Exception as e:
        raise Exception(f"Exception fetching tag {tag} from database: {e}")

    debug_log(4, f"fetched tag {tag} from database")
    return {"status": "ok", "tag": tag_data}


@app.route("/tags", endpoint="posttag", methods=["POST"])
@swag_from("swag/posttag.yaml", endpoint="posttag", methods=["POST"])
def create_tag():
    """Create a new tag"""
    debug_log(4, "start")
    try:
        data = request.get_json()
        tag_name = data["name"].lower()  # Force lowercase
        debug_log(4, f"Creating tag: {tag_name}")
    except (TypeError, KeyError):
        raise Exception("Missing or invalid 'name' field in request body")

    # Validate tag name (alphanumeric, hyphens, underscores only)
    if not tag_name or not all(c.isalnum() or c in "-_" for c in tag_name):
        return {
            "status": "error",
            "error": "Tag name must be non-empty and contain only alphanumeric characters, hyphens, or underscores",
        }, 400

    try:
        conn, cursor = _cursor()
        cursor.execute("INSERT INTO tag (name) VALUES (%s)", (tag_name,))
        conn.commit()
        new_id = cursor.lastrowid
    except Exception as e:
        if "Duplicate entry" in str(e):
            debug_log(3, f"Tag {tag_name} already exists")
            return {"status": "error", "error": f"Tag {tag_name} already exists"}, 409
        raise Exception(f"Exception creating tag {tag_name}: {e}")

    debug_log(3, f"Created new tag: {tag_name} (id: {new_id})")
    return {"status": "ok", "tag": {"id": new_id, "name": tag_name}}


@app.route("/tags/<tag>", endpoint="deletetag", methods=["DELETE"])
@swag_from("swag/deletetag.yaml", endpoint="deletetag", methods=["DELETE"])
def delete_tag(tag):
    """Delete a tag and remove it from all puzzles"""
    debug_log(4, f"start with tag: {tag}")
    tag_name = tag.lower()  # Normalize to lowercase

    try:
        conn, cursor = _cursor()

        # First, find the tag id
        cursor.execute("SELECT id FROM tag WHERE name = %s", (tag_name,))
        tag_row = cursor.fetchone()
        if not tag_row:
            debug_log(3, f"Tag '{tag_name}' not found for deletion")
            return {"status": "error", "error": f"Tag '{tag_name}' not found"}, 404

        tag_id = tag_row["id"]

        # Find all puzzles that have this tag and remove it from them
        # Locked so a concurrent tag edit can't re-add or drop a tag mid-sweep
        cursor.execute("SELECT id, tags FROM puzzle WHERE tags IS NOT NULL FOR UPDATE")
        puzzles = cursor.fetchall()

        puzzles_updated = 0
        for puzzle in puzzles:
            if puzzle["tags"]:
                current_tags = json.loads(puzzle["tags"])
                if tag_id in current_tags:
                    current_tags.remove(tag_id)
                    new_tags = json.dumps(current_tags) if current_tags else None
                    cursor.execute(
                        "UPDATE puzzle SET tags = %s WHERE id = %s",
                        (new_tags, puzzle["id"]),
                    )
                    puzzles_updated += 1

        # Now delete the tag from the tags table
        cursor.execute("DELETE FROM tag WHERE id = %s", (tag_id,))
        conn.commit()

        # Removing the tag rewrote puzzle.tags on every affected puzzle, which
        # changes what /all serves and what the UI filters on — invalidate.
        if puzzles_updated:
            invalidate_cache_with_stats()

        debug_log(
            3,
            f"Deleted tag '{tag_name}' (id: {tag_id}), removed from {puzzles_updated} puzzle(s)",
        )
        return {
            "status": "ok",
            "message": f"Tag '{tag_name}' deleted",
            "puzzles_updated": puzzles_updated,
        }

    except Exception as e:
        debug_log(1, f"Error deleting tag '{tag_name}': {e}")
        raise Exception(f"Error deleting tag '{tag_name}': {e}")


def _run_creation_step(code, step):
    """
    Execute a single puzzle creation step.  Raises on any error.

    Steps:
    1. Validate puzzle data and get round info
    2. Create Discord channel (or skip if SKIP_PUZZCORD)
    3. Create Google Sheet (or skip if SKIP_GOOGLE_API)
    4. Enable sheet tracking via Apps Script (or skip if SKIP_GOOGLE_API)
    5. Insert puzzle into database (sets sheetenabled=1 if step 4 succeeded)
    6. Finalize: set metadata, announce, cleanup temp storage

    Returns a dict with step results (always includes "status" and "step").
    """
    conn, cursor = _cursor()
    cursor.execute("SELECT * FROM temp_puzzle_creation WHERE code = %s", (code,))
    req = cursor.fetchone()
    if not req:
        raise Exception(f"Invalid or expired puzzle creation code: {code}")

    name = req["name"]
    round_id = req["round_id"]
    puzzle_uri = req["puzzle_uri"]
    ismeta = req["ismeta"]
    is_speculative = req["is_speculative"]

    debug_log(4, f"_run_creation_step {step} for puzzle {name}")

    if step == 1:
        round_name = get_round_part(round_id, "name")["round"]["name"]
        debug_log(3, f"Step 1: Validated puzzle {name} for round {round_name}")
        return {
            "status": "ok",
            "step": 1,
            "message": f"Validated puzzle data for {name}",
            "round_name": round_name,
        }

    elif step == 2:
        if configstruct.get("SKIP_PUZZCORD") == "true":
            debug_log(
                3, f"Step 2: Skipping Discord channel creation (SKIP_PUZZCORD enabled)"
            )
            return {
                "status": "ok",
                "step": 2,
                "skipped": True,
                "message": "Discord integration disabled",
            }

        round_name = get_round_part(round_id, "name")["round"]["name"]
        drive_uri = f"{configstruct['BIN_URI']}/doc.php?pname={name}"
        chat_channel = chat_create_channel_for_puzzle(
            name, round_name, puzzle_uri, drive_uri
        )
        chat_id = chat_channel[0]
        chat_link = chat_channel[1]

        cursor.execute(
            "UPDATE temp_puzzle_creation SET chat_channel_id = %s, chat_channel_link = %s WHERE code = %s",
            (chat_id, chat_link, code),
        )
        conn.commit()

        debug_log(3, f"Step 2: Created Discord channel for {name}")
        return {
            "status": "ok",
            "step": 2,
            "message": f"Created Discord channel for {name}",
            "chat_channel_id": chat_id,
            "chat_link": chat_link,
        }

    elif step == 3:
        if configstruct.get("SKIP_GOOGLE_API") == "true":
            debug_log(
                3, f"Step 3: Skipping Google Sheet creation (SKIP_GOOGLE_API enabled)"
            )
            return {
                "status": "ok",
                "step": 3,
                "skipped": True,
                "message": "Google API integration disabled",
            }

        round_drive_uri = get_round_part(round_id, "drive_uri")["round"]["drive_uri"]
        round_name = get_round_part(round_id, "name")["round"]["name"]
        round_drive_id = round_drive_uri.split("/")[-1]
        chat_link = req.get("chat_channel_link", "")

        drive_id, tracked = create_puzzle_sheet_with_tracking(
            round_drive_id,
            {
                "name": name,
                "roundname": round_name,
                "puzzle_uri": puzzle_uri,
                "chat_uri": chat_link,
            },
        )
        drive_uri = f"https://docs.google.com/spreadsheets/d/{drive_id}/edit#gid=1"

        # A copy of the tracked template already carries the bound tracker:
        # record it as activated now, and step 4 has nothing to do.
        cursor.execute(
            "UPDATE temp_puzzle_creation SET drive_id = %s, drive_uri = %s, addon_activated = %s WHERE code = %s",
            (drive_id, drive_uri, 1 if tracked else 0, code),
        )
        conn.commit()
        if tracked:
            increment_botstat(pblib.SHEET_STAT_TEMPLATE_COPIES, conn)

        debug_log(
            3,
            f"Step 3: Created Google Sheet for {name}"
            + (" from the tracked template" if tracked else ""),
        )
        return {
            "status": "ok",
            "step": 3,
            "message": f"Created Google Sheet for {name}",
            "drive_id": drive_id,
            "drive_uri": drive_uri,
            "tracked": tracked,
        }

    elif step == 4:
        if configstruct.get("SKIP_GOOGLE_API") == "true":
            debug_log(3, f"Step 4: Skipping sheet tracking (SKIP_GOOGLE_API enabled)")
            return {
                "status": "ok",
                "step": 4,
                "skipped": True,
                "message": "Google API integration disabled",
            }

        drive_id = req.get("drive_id", "")
        if not drive_id:
            debug_log(2, f"Step 4: No drive_id found for {name}, skipping activation")
            return {
                "status": "ok",
                "step": 4,
                "addon_activated": False,
                "message": f"No Google Sheet to activate for {name}",
            }

        if req.get("addon_activated"):
            debug_log(
                3,
                f"Step 4: Sheet for {name} was copied from the tracked template, no activation needed",
            )
            return {
                "status": "ok",
                "step": 4,
                "addon_activated": True,
                "from_template": True,
                "message": f"Sheet tracking enabled for {name} (tracked template)",
            }

        addon_activated = False
        try:
            result = try_activate_puzzle_sheet(drive_id, name)
            pblib.record_sheet_activation_stats(result, conn)
            addon_activated = result["status"] == pbgooglelib.ACTIVATION_ACTIVATED
            if not addon_activated:
                debug_log(
                    2,
                    f"Step 4: Apps Script activation for {name} ended {result['status']}: {result['error']}",
                )
        except Exception as ae:
            debug_log(
                2,
                f"Step 4: Apps Script activation failed for {name}, bigjimmy will fall back: {ae}",
            )

        if addon_activated:
            cursor.execute(
                "UPDATE temp_puzzle_creation SET addon_activated = 1 WHERE code = %s",
                (code,),
            )
            conn.commit()
            debug_log(3, f"Step 4: Sheet tracking enabled for {name}")
            return {
                "status": "ok",
                "step": 4,
                "addon_activated": True,
                "message": f"Sheet tracking enabled for {name}",
            }
        else:
            increment_botstat(pblib.SHEET_STAT_FALLBACKS, conn)
            debug_log(
                2,
                f"Step 4: Sheet tracking activation failed for {name}, bigjimmy will use legacy tracking "
                "and retry the activation",
            )
            return {
                "status": "ok",
                "step": 4,
                "addon_activated": False,
                "message": f"Sheet tracking activation failed for {name} — will use legacy tracking",
            }

    elif step == 5:
        chat_id = req.get("chat_channel_id", "")
        chat_link = req.get("chat_channel_link", "")
        drive_id = req.get("drive_id", "")
        drive_uri = req.get("drive_uri", "")
        addon_activated = req.get("addon_activated", 0)
        sheetenabled = 1 if addon_activated else 0

        cursor.execute(
            """
            INSERT INTO puzzle
            (name, puzzle_uri, round_id, chat_channel_id, chat_channel_link, chat_channel_name, drive_id, drive_uri, ismeta, sheetenabled)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                name,
                puzzle_uri,
                round_id,
                chat_id,
                chat_link,
                name,
                drive_id,
                drive_uri,
                ismeta,
                sheetenabled,
            ),
        )
        conn.commit()

        cursor.execute("SELECT id FROM puzzle WHERE name = %s", (name,))
        myid = cursor.fetchone()["id"]

        pblib.log_activity(myid, "create", _acting_solver_id(), "puzzleboss", conn)

        if ismeta:
            check_round_completion(round_id, conn)

        debug_log(
            3,
            f"Step 5: Inserted puzzle {name} into database with ID {myid} (sheetenabled={sheetenabled})",
        )
        return {
            "status": "ok",
            "step": 5,
            "message": f"Inserted puzzle {name} into database",
            "puzzle_id": myid,
        }

    elif step == 6:
        cursor.execute("SELECT id FROM puzzle WHERE name = %s", (name,))
        puzzle = cursor.fetchone()
        if not puzzle:
            raise Exception(f"Puzzle {name} not found in database")
        myid = puzzle["id"]

        if is_speculative:
            cursor.execute(
                "UPDATE puzzle SET status = 'Speculative' WHERE id = %s", (myid,)
            )
            conn.commit()
            debug_log(3, f"Set puzzle {name} status to Speculative")

        try:
            chat_announce_new(name)
        except Exception as e:
            debug_log(
                2, f"Step 6: Discord announcement failed for {name}, continuing: {e}"
            )
        invalidate_cache_with_stats()

        cursor.execute("DELETE FROM temp_puzzle_creation WHERE code = %s", (code,))
        conn.commit()

        debug_log(
            3, f"Step 6: Finalized puzzle {name} (ID {myid}) - announced and cleaned up"
        )
        return {
            "status": "ok",
            "step": 6,
            "message": f"Puzzle {name} creation complete!",
            "puzzle_id": myid,
            "is_speculative": is_speculative,
        }

    else:
        raise Exception(f"Invalid step: {step}. Must be 1-6")


@app.route("/puzzles", endpoint="post_puzzles", methods=["POST"])
@swag_from("swag/putpuzzle.yaml", endpoint="post_puzzles", methods=["POST"])
def create_puzzle():
    """
    One-shot puzzle creation (backwards compatible).
    Validates, stores in temp table, runs all 6 creation steps, returns result.
    """
    debug_log(4, "start")
    try:
        puzzle_data = request.get_json()
        debug_log(
            5, f"Incoming puzzle creation payload: {json.dumps(puzzle_data, indent=2)}"
        )
        if not puzzle_data or "puzzle" not in puzzle_data:
            return {"status": "error", "error": "Invalid JSON POST structure"}, 400

        puzzle = puzzle_data["puzzle"]
        name = puzzle.get("name", "").replace(" ", "")
        round_id = puzzle.get("round_id")
        puzzle_uri = puzzle.get("puzzle_uri", "")
        ismeta = puzzle.get("ismeta", False)
        debug_log(5, f"request data is - {puzzle}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")

    if not _valid_puzzle_uri(puzzle_uri):
        return {
            "status": "error",
            "error": "puzzle_uri must start with http:// or https://",
        }, 400

    # Check for duplicate
    conn, cursor = _cursor()
    cursor.execute("SELECT id FROM puzzle WHERE name = %s LIMIT 1", (name,))
    if cursor.fetchone():
        raise Exception(f"Duplicate puzzle name {name} detected")

    # Store in temp table and run all steps
    code = token_hex(8)
    conn, cursor = _cursor()
    cursor.execute(
        """
        INSERT INTO temp_puzzle_creation
        (code, name, round_id, puzzle_uri, ismeta, is_speculative)
        VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (code, name, round_id, puzzle_uri, ismeta, False),
    )
    conn.commit()

    try:
        results = {}
        for step in range(1, 7):
            results[step] = _run_creation_step(code, step)
    except Exception:
        # Clean up temp record on failure
        try:
            conn, cursor = _cursor()
            cursor.execute("DELETE FROM temp_puzzle_creation WHERE code = %s", (code,))
            conn.commit()
        except Exception:
            pass
        raise

    debug_log(
        3,
        f"puzzle {name} added to system fully (chat room, spreadsheet, database, etc.)!",
    )

    return {
        "status": "ok",
        "puzzle": {
            "id": results[5]["puzzle_id"],
            "name": name,
            "chat_channel_id": results[2].get("chat_channel_id", ""),
            "chat_link": results[2].get("chat_link", ""),
            "drive_uri": results[3].get("drive_uri", ""),
        },
    }


@app.route("/puzzles/stepwise", endpoint="post_puzzles_stepwise", methods=["POST"])
@swag_from(
    "swag/postpuzzlestepwise.yaml", endpoint="post_puzzles_stepwise", methods=["POST"]
)
def create_puzzle_stepwise():
    """
    Initiates step-by-step puzzle creation process.
    Validates puzzle data and returns a code for use with /createpuzzle/<code>.
    """
    debug_log(4, "start stepwise puzzle creation")
    try:
        puzzle_data = request.get_json()
        debug_log(
            5,
            f"Incoming stepwise puzzle creation payload: {json.dumps(puzzle_data, indent=2)}",
        )
        if not puzzle_data or "puzzle" not in puzzle_data:
            return {"status": "error", "error": "Invalid JSON POST structure"}, 400

        puzzle = puzzle_data["puzzle"]
        name = puzzle.get("name", "").replace(" ", "")
        round_id = puzzle.get("round_id")
        puzzle_uri = puzzle.get("puzzle_uri", "")
        ismeta = puzzle.get("ismeta", False)
        is_speculative = puzzle.get("is_speculative", False)
        debug_log(5, f"stepwise request data is - {puzzle}")
    except TypeError:
        return {
            "status": "error",
            "error": "Invalid JSON POST structure or empty POST",
        }, 400

    if not name or not round_id or not puzzle_uri:
        return {
            "status": "error",
            "error": "Missing required fields: name, round_id, puzzle_uri",
        }, 400

    if not _valid_puzzle_uri(puzzle_uri):
        return {
            "status": "error",
            "error": "puzzle_uri must start with http:// or https://",
        }, 400

    # Check for duplicate
    try:
        conn, cursor = _cursor()
        cursor.execute("SELECT id FROM puzzle WHERE name = %s LIMIT 1", (name,))
        existing_puzzle = cursor.fetchone()
    except Exception as e:
        return {
            "status": "error",
            "error": f"Database error checking for duplicate: {e}",
        }, 500

    if existing_puzzle:
        return {
            "status": "error",
            "error": f"Duplicate puzzle name {name} detected",
        }, 400

    # Validate round exists
    try:
        round_info = get_round_part(round_id, "name")
        if not round_info or "round" not in round_info:
            return {"status": "error", "error": f"Round ID {round_id} not found"}, 404
    except Exception:
        return {"status": "error", "error": f"Round ID {round_id} not found"}, 404

    code = token_hex(8)

    try:
        conn, cursor = _cursor()
        cursor.execute(
            """
            INSERT INTO temp_puzzle_creation
            (code, name, round_id, puzzle_uri, ismeta, is_speculative)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (code, name, round_id, puzzle_uri, ismeta, is_speculative),
        )
        conn.commit()
    except Exception as e:
        debug_log(1, f"Failed to store puzzle creation request: {e}")
        return {
            "status": "error",
            "error": f"Failed to store puzzle creation request: {e}",
        }, 500

    debug_log(3, f"Stepwise puzzle creation request stored with code {code}")

    return {
        "status": "ok",
        "code": code,
        "name": name,
        "message": "Puzzle creation request validated. Use /createpuzzle/<code>?step=N to proceed.",
    }


def _cleanup_temp_creation(code):
    """Remove the temp_puzzle_creation record for a failed creation attempt."""
    try:
        conn, cursor = _cursor()
        cursor.execute("DELETE FROM temp_puzzle_creation WHERE code = %s", (code,))
        conn.commit()
        debug_log(3, f"Cleaned up temp_puzzle_creation for code {code}")
    except Exception as cleanup_err:
        debug_log(
            2, f"Failed to clean up temp_puzzle_creation for code {code}: {cleanup_err}"
        )


@app.route("/createpuzzle/<code>", endpoint="get_createpuzzle", methods=["GET"])
@swag_from("swag/getcreatepuzzle.yaml", endpoint="get_createpuzzle", methods=["GET"])
def finish_puzzle_creation(code):
    """
    Step-by-step puzzle creation endpoint.
    Dispatches to _run_creation_step() for the requested step.
    """
    debug_log(4, f"finish_puzzle_creation called with code {code}")

    step = request.args.get("step")
    if not step:
        return {"status": "error", "error": "Missing step parameter"}, 400

    try:
        step = int(step)
    except ValueError:
        return {"status": "error", "error": "Step parameter must be an integer"}, 400

    try:
        return _run_creation_step(code, step)
    except MySQLdb._exceptions.IntegrityError:
        _cleanup_temp_creation(code)
        return {"status": "error", "error": "Duplicate puzzle detected"}, 400
    except Exception as e:
        debug_log(1, f"Step {step} error for code {code}: {e}")
        _cleanup_temp_creation(code)
        return {"status": "error", "error": f"Step {step} failed: {e}"}, 500


# activate_all stops starting new activations after this many seconds. One
# activation is about five Google calls plus at most one quota wait
# (ACTIVATE_ALL_MAX_RETRIES attempts), so the request ends well inside the
# 60-second gunicorn worker timeout.
ACTIVATE_ALL_TIME_BUDGET_SECONDS = 30
ACTIVATE_ALL_MAX_RETRIES = 2


@app.route("/puzzles/activate_all", endpoint="post_activate_all", methods=["POST"])
@swag_from("swag/postactivateall.yaml", endpoint="post_activate_all", methods=["POST"])
def activate_all_sheets():
    """
    Batch-activate the PB tracking add-on on unsolved puzzles where
    sheetenabled=0. Equivalent to the former puzzcord !activate_all command.

    Bounded so the request finishes well inside the gunicorn worker timeout:
    it stops starting activations after ACTIVATE_ALL_TIME_BUDGET_SECONDS, and
    stops at the first 429 (Google refuses projects.create per user, so the
    rest would be refused too). Whatever it did not reach is reported in
    "remaining"; bigjimmybot keeps retrying those in the background.
    """
    debug_log(3, "activate_all_sheets called")

    maybe_refresh_config()

    try:
        conn, cursor = _cursor()
        cursor.execute("""
            SELECT id, name, drive_id FROM puzzle
            WHERE sheetenabled = 0
              AND status <> 'Solved'
              AND drive_id IS NOT NULL
              AND drive_id <> ''
            ORDER BY id DESC
            """)
        puzzles = cursor.fetchall()
    except Exception as e:
        debug_log(1, f"activate_all_sheets error: {e}")
        return {"status": "error", "error": f"Database error: {e}"}, 500

    if not puzzles:
        return {
            "status": "ok",
            "message": "No puzzles need activation",
            "activated": 0,
            "failed": 0,
            "remaining": 0,
            "remaining_names": [],
            "rate_limited": False,
        }

    activated = 0
    failed = 0
    results = []
    rate_limited = False
    remaining_names = []
    started = time.monotonic()

    for index, puzzle in enumerate(puzzles):
        if (
            rate_limited
            or time.monotonic() - started >= ACTIVATE_ALL_TIME_BUDGET_SECONDS
        ):
            remaining_names = [p["name"] for p in puzzles[index:]]
            break
        try:
            result = try_activate_puzzle_sheet(
                puzzle["drive_id"], puzzle["name"], max_retries=ACTIVATE_ALL_MAX_RETRIES
            )
            pblib.record_sheet_activation_stats(result, conn)
            if result["status"] == pbgooglelib.ACTIVATION_ACTIVATED:
                conn2, cursor2 = _cursor()
                cursor2.execute(
                    "UPDATE puzzle SET sheetenabled = 1 WHERE id = %s",
                    (int(puzzle["id"]),),
                )
                conn2.commit()
                activated += 1
                results.append({"name": puzzle["name"], "status": "activated"})
            else:
                failed += 1
                entry = {"name": puzzle["name"], "status": "failed"}
                if result.get("error"):
                    entry["error"] = result["error"]
                results.append(entry)
                if result["status"] == pbgooglelib.ACTIVATION_RATE_LIMITED:
                    rate_limited = True
        except Exception as e:
            failed += 1
            results.append({"name": puzzle["name"], "status": "error", "error": str(e)})
            debug_log(2, f"activate_all: error activating {puzzle['name']}: {e}")

    remaining = len(remaining_names)
    debug_log(
        3,
        f"activate_all_sheets: {activated} activated, {failed} failed, {remaining} not attempted "
        f"out of {len(puzzles)} total (rate_limited={rate_limited})",
    )

    message = f"Activated {activated}/{len(puzzles)} sheets"
    if remaining:
        reason = (
            "Google is rate-limiting script creation"
            if rate_limited
            else "time budget used"
        )
        message += (
            f"; {remaining} not attempted ({reason}), bigjimmy will keep retrying them"
        )

    return {
        "status": "ok",
        "message": message,
        "activated": activated,
        "failed": failed,
        "results": results,
        "remaining": remaining,
        "remaining_names": remaining_names,
        "rate_limited": rate_limited,
    }


# ── Tracked sheet template ──────────────────────────────────────────

SHEET_TEMPLATE_CONFIG_KEY = "PUZZLE_SHEET_TEMPLATE_ID"
SHEET_TEMPLATE_SCRIPT_CONFIG_KEY = "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID"


def _store_config_value(cursor, key, value):
    """Upsert one config row and apply it to this worker at once (others
    pick it up on their next config refresh)."""
    cursor.execute(
        "INSERT INTO config (`key`, `val`) VALUES (%s, %s) ON DUPLICATE KEY UPDATE `val`=%s",
        (key, value, value),
    )
    configstruct[key] = value


@app.route("/google/sheet_template", endpoint="post_sheet_template", methods=["POST"])
@swag_from(
    "swag/postsheettemplate.yaml", endpoint="post_sheet_template", methods=["POST"]
)
@admin_token_gated
def post_sheet_template():
    """Build or refresh the tracked puzzle-sheet template.

    With a template and its script id already stored (and no "rebuild": true
    in the body), pushes the current GOOGLE_APPS_SCRIPT_CODE / manifest to
    the template's bound script: no projects.create, so it works even while
    Google is refusing script creation. Otherwise (or if that push fails for
    any reason but a 429) builds a new template, one projects.create, and
    stores its ids in PUZZLE_SHEET_TEMPLATE_ID / PUZZLE_SHEET_TEMPLATE_SCRIPT_ID.
    """
    debug_log(4, "start")
    if configstruct.get("SKIP_GOOGLE_API", "false") == "true":
        return {
            "status": "error",
            "error": "Google API integration is disabled (SKIP_GOOGLE_API)",
        }, 400

    data = request.get_json(silent=True) or {}
    rebuild = data.get("rebuild") is True

    try:
        template_id = pbgooglelib.tracked_template_id()
        script_id = str(
            configstruct.get(SHEET_TEMPLATE_SCRIPT_CONFIG_KEY, "") or ""
        ).strip()

        if template_id and script_id and not rebuild:
            result = pbgooglelib.refresh_sheet_template_script(script_id)
            if result["status"] == pbgooglelib.ACTIVATION_ACTIVATED:
                debug_log(
                    2,
                    f"Tracked sheet template {template_id} refreshed with current script code",
                )
                return {
                    "status": "ok",
                    "action": "refreshed",
                    "template_id": str(template_id),
                    "script_id": str(script_id),
                }
            if result["status"] == pbgooglelib.ACTIVATION_RATE_LIMITED:
                return {
                    "status": "error",
                    "error": f"Google is rate-limiting Apps Script calls, try again later: {result['error']}",
                }, 429
            debug_log(
                2,
                f"Could not refresh template script {script_id} ({result['error']}); building a new template",
            )

        result = pbgooglelib.build_sheet_template()
        if result["status"] != pbgooglelib.ACTIVATION_ACTIVATED:
            if result.get("rate_limited_hits"):
                increment_botstat(
                    pblib.SHEET_STAT_RATE_LIMITED,
                    mysql.connection,
                    result["rate_limited_hits"],
                )
            if result["status"] == pbgooglelib.ACTIVATION_RATE_LIMITED:
                return {
                    "status": "error",
                    "error": "Google is refusing to create Apps Script projects for this user right now "
                    f"(per-user quota); try again later: {result['error']}",
                }, 429
            return {
                "status": "error",
                "error": f"Building the sheet template failed: {result['error']}",
            }, 500

        new_template_id = str(result["template_id"])
        new_script_id = str(result["script_id"])
        conn, cursor = _cursor()
        _store_config_value(cursor, SHEET_TEMPLATE_CONFIG_KEY, new_template_id)
        _store_config_value(cursor, SHEET_TEMPLATE_SCRIPT_CONFIG_KEY, new_script_id)
        conn.commit()
        debug_log(
            2,
            f"Tracked sheet template built and stored: {new_template_id} (script {new_script_id}); "
            f"previous template: {template_id or 'none'}",
        )
        return {
            "status": "ok",
            "action": "built",
            "template_id": new_template_id,
            "script_id": new_script_id,
            "previous_template_id": str(template_id) if template_id else None,
        }
    except Exception as e:
        debug_log(1, f"Sheet template build/refresh failed: {e}")
        return {
            "status": "error",
            "error": f"Sheet template build/refresh failed: {e}",
        }, 500


@app.route("/rounds", endpoint="post_rounds", methods=["POST"])
@swag_from("swag/putround.yaml", endpoint="post_rounds", methods=["POST"])
def create_round():
    debug_log(4, "start")
    try:
        data = request.get_json()
        roundname = sanitize_puzzle_name(data["name"])
        debug_log(5, f"request data is - {data}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception("Expected field (name) missing.")

    if not roundname or roundname == "":
        raise Exception("Round with empty name disallowed")

    # Check for duplicate
    try:
        conn, cursor = _cursor()
        cursor.execute("SELECT id FROM round WHERE name = %s LIMIT 1", (roundname,))
        existing_round = cursor.fetchone()
    except Exception as e:
        raise Exception(
            "Exception checking database for duplicate round before insert"
        ) from e

    if existing_round:
        raise Exception(f"Duplicate round name {roundname} detected")

    chat_status = chat_announce_round(roundname)
    debug_log(4, f"return from announcing round in chat is - {chat_status}")

    if chat_status is None:
        raise Exception("Error in announcing new round in chat")

    debug_log(4, "Making call to create google drive folder for round")
    round_drive_id = create_round_folder(roundname)
    round_drive_uri = f"https://drive.google.com/drive/u/1/folders/{round_drive_id}"
    debug_log(5, f"Round drive URI created: {round_drive_uri}")
    # Actually insert into the database
    conn, cursor = _cursor()
    cursor.execute(
        "INSERT INTO round (name, drive_uri) VALUES (%s, %s)",
        (roundname, round_drive_uri),
    )
    conn.commit()

    debug_log(3, f"round {roundname} added to database! drive_uri: {round_drive_uri}")

    # Invalidate /allcached since new round was created
    invalidate_cache_with_stats()

    return {"status": "ok", "round": {"name": roundname}}


@app.route("/rbac/<priv>/<uid>", endpoint="post_rbac_priv_uid", methods=["POST"])
@swag_from("swag/putrbacprivuid.yaml", endpoint="post_rbac_priv_uid", methods=["POST"])
@admin_token_gated
def set_priv(priv, uid):
    debug_log(4, f"start. priv: {priv}, uid {uid}")
    # priv is interpolated as a SQL identifier — allowlist it.
    if priv not in PRIV_COLUMNS:
        return {"error": f"Invalid priv: {priv}"}, 400
    try:
        data = request.get_json()
        debug_log(4, f"post data: {data}")
        value = data["allowed"]
        if value != "YES" and value != "NO":
            raise Exception(
                "Improper privset allowed syntax. e.g. {'allowed':'YES'} or {'allowed':'NO'}"
            )
    except Exception as e:
        raise Exception(f"Error interpreting privset JSON allowed field: {e}")
    debug_log(3, f"Attempting privset of uid {uid}:  {priv} = {value}")

    # Actually insert into the database
    try:
        conn, cursor = _cursor()
        cursor.execute(
            f"INSERT INTO privs (uid, {priv}) VALUES (%s, %s) ON DUPLICATE KEY UPDATE uid=%s, {priv}=%s",
            (uid, value, uid, value),
        )
        conn.commit()
    except Exception as e:
        raise Exception(
            f"Error modifying priv table for uid {uid} priv {priv} value {value}. Is priv string valid?"
        ) from e

    return {"status": "ok"}


def _update_single_round_part(id, part, value):
    """
    Internal helper to update a single round part.
    Returns the updated value.
    Raises Exception on error.
    """
    if value == "NULL":
        value = None

    # part is interpolated as a SQL identifier — allowlist it.
    if part not in ROUND_UPDATABLE_COLUMNS:
        raise BadRequest(f"Invalid round part: {part}")
    try:
        conn, cursor = _cursor()
        cursor.execute(f"UPDATE round SET {part} = %s WHERE id = %s", (value, id))
        conn.commit()
    except Exception as e:
        raise Exception(f"Exception in modifying {part} of round {id}: {e}")

    debug_log(3, f"round {id} {part} updated to {value}")
    return value


@app.route("/rounds/<id>", endpoint="post_round", methods=["POST"])
@swag_from("swag/postround.yaml", endpoint="post_round", methods=["POST"])
def update_round_multi(id):
    """Update multiple round parts in a single call."""
    debug_log(4, f"start. id: {id}")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")

    if not data or not isinstance(data, dict):
        raise Exception("Expected JSON object with round parts to update")

    updated_parts = {}

    for part, value in data.items():
        updated_value = _update_single_round_part(id, part, value)
        updated_parts[part] = updated_value

    # Invalidate cache once after all updates
    invalidate_cache_with_stats()

    return {"status": "ok", "round": {"id": int(id), **updated_parts}}


@app.route("/rounds/<id>/<part>", endpoint="post_round_part", methods=["POST"])
@swag_from("swag/putroundpart.yaml", endpoint="post_round_part", methods=["POST"])
def update_round_part(id, part):
    """Update a single round part."""
    debug_log(4, f"start. id: {id}, part: {part}")
    try:
        data = request.get_json()
        value = data[part]
        debug_log(5, f"request data is - {data}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception(f"Expected field ({part}) missing.")

    updated_value = _update_single_round_part(id, part, value)

    # Invalidate /allcached since round data changed
    invalidate_cache_with_stats()

    return {"status": "ok", "round": {"id": int(id), part: updated_value}}


@app.route("/solvers", endpoint="post_solver", methods=["POST"])
@swag_from("swag/putsolver.yaml", endpoint="post_solver", methods=["POST"])
def create_solver():
    debug_log(4, "start")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
        name = sanitize_puzzle_name(data["name"])
        fullname = data["fullname"]
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception("One or more expected fields (name, fullname) missing.")

    # Actually insert into the database
    try:
        conn, cursor = _cursor()
        cursor.execute(
            "INSERT INTO solver (name, fullname) VALUES (%s, %s)", (name, fullname)
        )
        conn.commit()
    except MySQLdb._exceptions.IntegrityError:
        raise Exception(
            f"MySQL integrity failure. Does another solver with the same name {name} exist?"
        )
    except Exception as e:
        raise Exception(f"Exception in insertion of solver {name} into database") from e

    debug_log(3, f"solver {name} added to database!")

    return {"status": "ok", "solver": {"name": name, "fullname": fullname}}


def _update_single_puzzle_part(id, part, value, mypuzzle, source="puzzleboss"):
    """
    Internal helper to update a single puzzle part.
    Returns the updated value (may be modified, e.g. uppercased answer).
    Raises Exception on error.
    """
    if part == "lastact":
        set_new_activity_for_puzzle(id, value)

    elif part == "status":
        debug_log(4, "part to update is status")
        if value == mypuzzle["puzzle"]["status"]:
            # Setting the status a puzzle already has changes nothing, so it
            # does nothing: no write, no activity row, and above all no repeat
            # of the Discord attention announcement (two people typing !eyes
            # in a channel used to announce twice).
            debug_log(4, f"Puzzle {id} is already {value}; nothing to do")
        elif mypuzzle["puzzle"]["status"] == "Solved" and value != "Solved":
            # A status picked in the seconds after someone else entered the
            # answer used to overwrite Solved silently, leaving an answered
            # puzzle that was not solved; whoever noticed re-entered the answer
            # and the solve was announced twice. A solved puzzle now keeps its
            # status. Un-solving is a deliberate act: clear the answer.
            # (Puzzcord's !unsolved sends answer=None, which already sets the
            # status to Being worked, so its following status write is the
            # no-op above.)
            if value == "Being worked" and not mypuzzle["puzzle"]["answer"]:
                update_puzzle_part_in_db(id, part, value, source)
            else:
                raise Conflict(
                    f"Puzzle {mypuzzle['puzzle']['name']} is solved, so its status cannot be changed. "
                    "To un-solve it, clear its answer (puzztech: puzzle settings, Un-solve)."
                )
        elif value == "Solved":
            if mypuzzle["puzzle"]["status"] == "Solved":
                raise Exception(f"Puzzle {id} is already solved! Refusing to re-solve.")
            # Don't mark puzzle as solved if there is no answer filled in
            if not mypuzzle["puzzle"]["answer"]:
                raise Exception(
                    f"Puzzle {id} has no answer! Refusing to mark as solved."
                )
            else:
                debug_log(
                    3,
                    f"Puzzle id {id} name {mypuzzle['puzzle']['name']} has been Solved!!!",
                )
                clear_puzzle_solvers(id, mysql.connection)
                update_puzzle_part_in_db(
                    id, "xyzloc", "", source
                )  # Clear location on solve
                update_puzzle_part_in_db(id, part, value, source)

                # Check if this is a meta puzzle and if all metas in the round are solved
                if mypuzzle["puzzle"]["ismeta"]:
                    check_round_completion(
                        mypuzzle["puzzle"]["round_id"], mysql.connection
                    )

                # Announce last: best-effort Discord I/O must not undo or
                # block the already-committed solve.
                try:
                    chat_announce_solved(mypuzzle["puzzle"]["name"])
                except Exception as e:
                    debug_log(
                        2,
                        f"Discord solve announcement failed for {mypuzzle['puzzle']['name']}, continuing: {e}",
                    )
        elif value in ("Needs eyes", "Critical", "WTF"):
            # These statuses trigger an attention announcement (best-effort)
            update_puzzle_part_in_db(id, part, value, source)
            try:
                chat_announce_attention(mypuzzle["puzzle"]["name"])
            except Exception as e:
                debug_log(
                    2,
                    f"Discord attention announcement failed for {mypuzzle['puzzle']['name']}, continuing: {e}",
                )
        else:
            # All other valid statuses (Being worked, Unnecessary, Under control, Waiting for HQ, Grind, etc.)
            # Activity logging handled by update_puzzle_field() for all non-Solved status changes
            update_puzzle_part_in_db(id, part, value, source)

    elif part == "ismeta":
        # When setting a puzzle as meta, just update it directly
        update_puzzle_part_in_db(id, part, value, source)
        pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)

        # Check round completion whenever metaness changes
        # This handles both marking rounds as solved AND unmarking them if a new unsolved meta is added
        check_round_completion(mypuzzle["puzzle"]["round_id"], mysql.connection)

    elif part == "xyzloc":
        update_puzzle_part_in_db(id, part, value, source)

        pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)

        if (value is not None) and (value != ""):
            chat_say_something(
                mypuzzle["puzzle"]["chat_channel_id"],
                f"**ATTENTION:** {mypuzzle['puzzle']['name']} is being worked on at {value}",
            )
        else:
            debug_log(3, "puzzle xyzloc removed. skipping discord announcement")

    elif part == "answer":
        if (value == "" or value is None) and mypuzzle["puzzle"]["status"] == "Solved":
            _unsolve_puzzle(id, mypuzzle, source)
            value = None
        elif (
            value != ""
            and value is not None
            and mypuzzle["puzzle"]["status"] == "Solved"
        ):
            # Already solved: this is the same answer entered again, or a
            # correction. Neither is a new solve, so nothing is announced.
            value = value.upper()
            if value == (mypuzzle["puzzle"]["answer"] or ""):
                debug_log(
                    3, f"Puzzle id {id} already solved with this answer; nothing to do"
                )
            else:
                update_puzzle_part_in_db(id, part, value, source)
                pblib.log_activity(
                    id, "change", _acting_solver_id(), source, mysql.connection
                )
                debug_log(
                    3,
                    f"Puzzle id {id} name {mypuzzle['puzzle']['name']}: answer corrected to {value}",
                )
        elif value != "" and value is not None:
            # Mark puzzle as solved automatically when answer is filled in
            update_puzzle_part_in_db(id, "status", "Solved", source)
            value = value.upper()
            update_puzzle_part_in_db(id, part, value, source)
            debug_log(
                3,
                f"Puzzle id {id} name {mypuzzle['puzzle']['name']} has been Solved!!!",
            )
            clear_puzzle_solvers(id, mysql.connection)
            update_puzzle_part_in_db(
                id, "xyzloc", "", source
            )  # Clear location on solve

            pblib.log_activity(
                id, "solve", _acting_solver_id(), source, mysql.connection
            )

            # Check if this is a meta puzzle and if all metas in the round are solved
            if mypuzzle["puzzle"]["ismeta"]:
                check_round_completion(mypuzzle["puzzle"]["round_id"], mysql.connection)

            # Announce last: best-effort Discord I/O must not undo or block
            # the already-committed solve.
            try:
                chat_announce_solved(mypuzzle["puzzle"]["name"])
            except Exception as e:
                debug_log(
                    2,
                    f"Discord solve announcement failed for {mypuzzle['puzzle']['name']}, continuing: {e}",
                )

    elif part == "comments":
        update_puzzle_part_in_db(id, part, value, source)
        chat_say_something(
            mypuzzle["puzzle"]["chat_channel_id"],
            f"**ATTENTION** new comment for puzzle {mypuzzle['puzzle']['name']}: {value}",
        )

        pblib.log_activity(id, "comment", _acting_solver_id(), source, mysql.connection)

    elif part == "round":
        update_puzzle_part_in_db(id, part, value, source)
        # This obviously needs some sanity checking

    elif part == "round_id":
        # Validate that the round exists
        conn, cursor = _cursor()
        cursor.execute("SELECT id FROM round WHERE id = %s", (value,))
        if not cursor.fetchone():
            raise Exception(f"Round ID {value} not found")

        # Update the puzzle's round
        update_puzzle_part_in_db(id, part, value, source)

        # Notify Discord to move the channel to the new round category
        # Re-fetch puzzle to get current name (in case it was updated earlier in this request)
        updated_puzzle = get_one_puzzle(id)
        chat_announce_move(updated_puzzle["puzzle"]["name"])

        pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)

    elif part == "name":
        # Update puzzle name (strip spaces like in create_puzzle)
        sanitized_name = value.replace(" ", "")
        if not sanitized_name:
            raise Exception("Puzzle name cannot be empty")

        # Check for duplicate names
        conn, cursor = _cursor()
        cursor.execute(
            "SELECT id FROM puzzle WHERE name = %s AND id != %s", (sanitized_name, id)
        )
        if cursor.fetchone():
            raise Exception(f"Duplicate puzzle name {sanitized_name} detected")

        update_puzzle_part_in_db(id, part, sanitized_name, source)
        pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)

    elif part == "puzzle_uri":
        # Update puzzle URI
        if not _valid_puzzle_uri(value):
            raise BadRequest("puzzle_uri must start with http:// or https://")
        update_puzzle_part_in_db(id, part, value, source)

    elif part == "sheetcount":
        # Simple integer update for sheet count (set by bigjimmybot)
        update_puzzle_part_in_db(id, part, value, source)

    elif part == "tags":
        # Tags manipulation: {"tags": {"add": "tagname"}} or {"tags": {"remove": "tagname"}} or {"tags": {"add_id": 123}} or {"tags": {"remove_id": 123}}
        conn, cursor = _cursor()

        # Resolve the tag first: auto-creating one commits, which would
        # release the row lock taken below.
        if "add" in value:
            # Add by tag name (auto-create if doesn't exist)
            tag_name = value["add"].lower()  # Force lowercase

            # Validate tag name
            if not tag_name or not all(c.isalnum() or c in "-_" for c in tag_name):
                raise Exception(
                    "Tag name must be non-empty and contain only alphanumeric characters, hyphens, or underscores"
                )

            cursor.execute("SELECT id FROM tag WHERE name = %s", (tag_name,))
            tag_row = cursor.fetchone()
            if not tag_row:
                # Auto-create the tag
                cursor.execute("INSERT INTO tag (name) VALUES (%s)", (tag_name,))
                conn.commit()
                tag_id = cursor.lastrowid
                debug_log(3, f"Auto-created tag {tag_name} (id: {tag_id})")
            else:
                tag_id = tag_row["id"]
            adding, label = True, f"tag {tag_name}"

        elif "add_id" in value or "remove_id" in value:
            # By tag ID - validate it's an integer first
            adding = "add_id" in value
            opname = "add_id" if adding else "remove_id"
            try:
                tag_id = int(value[opname])
            except (ValueError, TypeError):
                raise Exception(f"{opname} must be an integer")

            cursor.execute("SELECT name FROM tag WHERE id = %s", (tag_id,))
            if not cursor.fetchone():
                raise Exception(f"Tag id {tag_id} not found")
            label = f"tag id {tag_id}"

        elif "remove" in value:
            # Remove by tag name
            tag_name = value["remove"].lower()  # Force lowercase for lookup
            cursor.execute("SELECT id FROM tag WHERE name = %s", (tag_name,))
            tag_row = cursor.fetchone()
            if not tag_row:
                raise Exception(f"Tag '{tag_name}' not found")
            tag_id = tag_row["id"]
            adding, label = False, f"tag {tag_name}"

        else:
            raise Exception(
                "Invalid tags operation. Use {add: 'name'}, {add_id: id}, {remove: 'name'}, or {remove_id: id}"
            )

        # Read-modify-write under a row lock, so concurrent tag edits on the
        # same puzzle serialize instead of one silently overwriting the other.
        cursor.execute("SELECT tags FROM puzzle WHERE id = %s FOR UPDATE", (id,))
        row = cursor.fetchone()
        current_tags = json.loads(row["tags"]) if row["tags"] else []

        tag_changed = (
            (tag_id not in current_tags) if adding else (tag_id in current_tags)
        )
        if tag_changed:
            if adding:
                current_tags.append(tag_id)
            else:
                current_tags.remove(tag_id)
            cursor.execute(
                "UPDATE puzzle SET tags = %s WHERE id = %s",
                (json.dumps(current_tags), id),
            )
        conn.commit()  # also releases the lock when nothing changed

        if tag_changed:
            if adding:
                debug_log(3, f"Added {label} to puzzle {id}")
                increment_botstat("tags_assigned_total", mysql.connection)
            else:
                debug_log(3, f"Removed {label} from puzzle {id}")
        else:
            debug_log(4, f"{label} already {'on' if adding else 'not on'} puzzle {id}")

        # Log tag change to activity table (the acting solver, else system)
        # Use 'comment' type so it doesn't affect lastsheetact (which tracks 'revise' only)
        if tag_changed:
            pblib.log_activity(
                id, "comment", _acting_solver_id(), source, mysql.connection
            )
            # Tags appear in puzzle_view and the UI filters on them, so a tag
            # change is structural for the /all blob — invalidate (this handler
            # updates puzzle.tags directly, bypassing update_puzzle_field's
            # STRUCTURAL_PUZZLE_FIELDS allowlist).
            invalidate_cache_with_stats()

    elif part in ("chat_channel_id", "drive_uri"):
        update_puzzle_part_in_db(id, part, value, source)
        pblib.log_activity(id, "change", _acting_solver_id(), source, mysql.connection)

    else:
        # For any other part, update it directly — but only real puzzle
        # columns (pblib's allowlist backstops this with a ValueError).
        if part not in pblib.PUZZLE_UPDATABLE_COLUMNS:
            raise BadRequest(f"Invalid puzzle part: {part}")
        update_puzzle_part_in_db(id, part, value, source)

    debug_log(
        3,
        f"puzzle name {mypuzzle['puzzle']['name']}, id {id}, part {part} has been set to {value}",
    )

    return value


@app.route("/puzzles/<id>", endpoint="post_puzzle", methods=["POST"])
@swag_from("swag/postpuzzle.yaml", endpoint="post_puzzle", methods=["POST"])
def update_puzzle_multi(id):
    """Update multiple puzzle parts in a single call."""
    debug_log(4, f"start. id: {id}")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")

    if not data or not isinstance(data, dict):
        raise Exception("Expected JSON object with puzzle parts to update")

    # Get source for activity logging if provided
    source = data.pop("source", "puzzleboss") if "source" in data else "puzzleboss"

    # Reject sensitive operations that should use single-part endpoint for safety
    if "answer" in data:
        raise Exception(
            "Cannot update 'answer' via multi-part endpoint. Use POST /puzzles/<id>/answer instead."
        )
    if "status" in data and data["status"] == "Solved":
        raise Exception(
            "Cannot set status to 'Solved' via multi-part endpoint. Use POST /puzzles/<id>/status instead."
        )

    # Check if this is a legit puzzle
    mypuzzle = get_one_puzzle(id)
    debug_log(5, f"return value from get_one_puzzle {id} is {mypuzzle}")
    if isinstance(mypuzzle, tuple):
        return mypuzzle  # (error body, 404): no such puzzle
    if "status" not in mypuzzle or mypuzzle["status"] != "ok":
        raise Exception(f"Error looking up puzzle {id}")

    updated_parts = {}

    for part, value in data.items():
        # Strip spaces if this is a name update
        if part == "name":
            value = value.replace(" ", "")

        updated_value = _update_single_puzzle_part(id, part, value, mypuzzle, source)
        updated_parts[part] = updated_value

    # No handler-level invalidation: every part update routes through
    # pblib.update_puzzle_field, which invalidates the blob iff the field
    # is in STRUCTURAL_PUZZLE_FIELDS. Non-structural fields ride the TTL;
    # lastact is a pure activity INSERT handled by write-through.

    return {"status": "ok", "puzzle": {"id": int(id), **updated_parts}}


@app.route("/puzzles/<id>/<part>", endpoint="post_puzzle_part", methods=["POST"])
@swag_from("swag/putpuzzlepart.yaml", endpoint="post_puzzle_part", methods=["POST"])
def update_puzzle_part(id, part):
    """Update a single puzzle part."""
    debug_log(4, f"start. id: {id}, part: {part}")
    try:
        data = request.get_json()
        debug_log(5, f"request data is - {data}")
        value = data[part]
        # Strip spaces if this is a name update
        if part == "name":
            value = value.replace(" ", "")
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception(f"Expected {part} field missing")

    # Get source for activity logging if provided
    source = data.get("source", "puzzleboss")

    # Check if this is a legit puzzle
    mypuzzle = get_one_puzzle(id)
    debug_log(5, f"return value from get_one_puzzle {id} is {mypuzzle}")
    if isinstance(mypuzzle, tuple):
        return mypuzzle  # (error body, 404): no such puzzle
    if "status" not in mypuzzle or mypuzzle["status"] != "ok":
        raise Exception(f"Error looking up puzzle {id}")

    updated_value = _update_single_puzzle_part(id, part, value, mypuzzle, source)

    # No handler-level invalidation — see the multi-part handler note.

    return {"status": "ok", "puzzle": {"id": int(id), part: updated_value}}


@app.route("/account", endpoint="post_new_account", methods=["POST"])
@swag_from("swag/putnewaccount.yaml", endpoint="post_new_account", methods=["POST"])
def new_account():
    """Start a signup. No password is collected or stored here: the Google
    Workspace account's real password is chosen by the account owner at
    their first Google sign-in (see finish_account / provision_new_google_user),
    which also means nothing here needs to be treated as a secret at rest.
    """
    debug_log(4, "start.")
    try:
        data = request.get_json()
        username = data["username"]
        fullname = data["fullname"]
        email = data["email"]
        debug_log(
            5, f"request data: username={username} fullname={fullname} email={email}"
        )
    except TypeError:
        raise Exception("failed due to invalid JSON POST structure or empty POST")
    except KeyError:
        raise Exception("Expected field missing (username, fullname, or email)")

    if _solver_exists(username):
        debug_log(
            2,
            f"Account creation rejected: username {username} already exists",
        )
        return {
            "status": "error",
            "error": f"Username {username} already exists. Use Google's password recovery to reset your password.",
        }, 400

    # Generate the code
    code = token_hex(4)
    debug_log(4, f"code picked: {code}")

    # Actually insert into the database
    try:
        conn, cursor = _cursor()
        cursor.execute(
            """
            INSERT INTO newuser
            (username, fullname, email, code)
            VALUES (%s, %s, %s, %s)
            """,
            (username, fullname, email, code),
        )
        conn.commit()
    except TypeError:
        raise Exception(
            f"Exception in insertion of unverified user request {username} into database"
        )

    email_result = email_user_verification(email, code, fullname, username)
    if email_result == "OK":
        debug_log(
            3,
            f"unverified new user {username} added to database with verification code {code}. email sent.",
        )
        return {"status": "ok", "code": code}

    debug_log(
        2,
        f"unverified new user {username} added but email failed: {email_result}",
    )
    return {"status": "ok", "code": code, "email_error": email_result}


PROVISION_COOLDOWN_MINUTES = 10


def _claim_provisioning_slot(code):
    """Atomically mark this signup code as having provisioned Google within
    the last PROVISION_COOLDOWN_MINUTES. Returns False if another request
    already holds the slot. This serializes concurrent step-2 calls for one
    code (a double-click or two tabs would otherwise each reissue a password,
    invalidating the email the other just sent) and caps how often a leaked
    code can be used to re-trigger a password email."""
    conn, cursor = _cursor()
    cursor.execute(
        """
        UPDATE newuser SET provisioned_at = NOW()
        WHERE code = %s
          AND (provisioned_at IS NULL
               OR provisioned_at < NOW() - INTERVAL %s MINUTE)
        """,
        (code, PROVISION_COOLDOWN_MINUTES),
    )
    conn.commit()
    return cursor.rowcount == 1


def _release_provisioning_slot(code):
    conn, cursor = _cursor()
    cursor.execute("UPDATE newuser SET provisioned_at = NULL WHERE code = %s", (code,))
    conn.commit()


def _provision_google_account_and_notify(code, username, firstname, lastname, email):
    """Create/reissue the Google Workspace account (see provision_new_google_user)
    and, if a one-time password was actually issued, email it to the account
    owner. Raises on failure.

    Returns a dict with: message (human-readable status), reissued (bool),
    temp_password (str or None; the caller may forward it to the browser as a
    same-session convenience -- the email is the durable copy -- but must
    never log or store it), email_error (str or None), cooldown (bool: True
    if this code provisioned within the last PROVISION_COOLDOWN_MINUTES and
    nothing was done).
    """
    result = {
        "message": "",
        "reissued": False,
        "temp_password": None,
        "email_error": None,
        "cooldown": False,
    }

    if not _claim_provisioning_slot(code):
        debug_log(
            3,
            f"User {username}: Google provisioning requested again within cooldown; not reissuing",
        )
        result["message"] = (
            "Google account set up moments ago; check your email for the one-time password"
        )
        result["cooldown"] = True
        return result

    try:
        status, temp_password, message = provision_new_google_user(
            username, firstname, lastname, email
        )
    except Exception:
        _release_provisioning_slot(code)
        raise
    if status == "error":
        _release_provisioning_slot(code)
        raise Exception(f"Failed to create Google account: {message}")

    if status == "already_active":
        debug_log(
            4, f"User {username}: Google account already fully set up; nothing to do"
        )
        result["message"] = "Google account already set up"
        return result

    reissued = status == "reissued"
    email_result = email_temp_password(
        email, f"{firstname} {lastname}", username, temp_password, reissued=reissued
    )
    if email_result != "OK":
        # The account/password exists regardless -- don't fail the signup over
        # a mail delivery hiccup, but make sure it's loud in the logs and in
        # the response, since the browser is now the only copy.
        debug_log(
            1,
            f"User {username}: Google account {status} but temp-password email failed: {email_result}",
        )
        result["email_error"] = email_result
    else:
        debug_log(4, f"User {username}: Google account {status}; temp password emailed")

    result["message"] = (
        "Google account password reissued" if reissued else "Google account created"
    )
    result["reissued"] = reissued
    result["temp_password"] = temp_password
    return result


@app.route("/finishaccount/<code>", endpoint="get_finish_account", methods=["GET"])
@swag_from("swag/getfinishaccount.yaml", endpoint="get_finish_account", methods=["GET"])
def finish_account(code):
    """
    Account creation endpoint with optional step parameter for progress tracking.

    Steps:
      1 - Validate verification code
      2 - Create Google Workspace account (random one-time password, emailed
          to the owner -- never stored; see provision_new_google_user)
      3 - Add to solver database (skipped if solver already exists)
      4 - Cleanup (delete temporary newuser entry)

    If no step parameter, runs all steps at once (backward compatible).
    """
    step = request.args.get("step", None)
    debug_log(4, f"start. code {code}, step {step}")

    # Always validate code and get user info first
    try:
        conn, cursor = _cursor()
        cursor.execute(
            """
            SELECT username, fullname, email, created_at
            FROM newuser
            WHERE code = %s
            """,
            (code,),
        )
        newuser = cursor.fetchone()

        username = newuser["username"]
        fullname = newuser["fullname"]
        email = newuser["email"]
        debug_log(
            5, f"newuser lookup: username={username} fullname={fullname} email={email}"
        )

        # Check code expiration (48 hours)
        import datetime

        created_at = newuser["created_at"]
        if isinstance(created_at, str):
            created_at = datetime.datetime.fromisoformat(created_at)
        age = datetime.datetime.now() - created_at
        if age.total_seconds() > 48 * 3600:
            # Clean up the expired entry
            cursor.execute("DELETE FROM newuser WHERE code = %s", (code,))
            conn.commit()
            raise Exception("Verification code has expired. Please register again.")

    except TypeError:
        raise Exception(f"Code {code} is not valid.")

    debug_log(
        4,
        f"valid code. username: {username} fullname: {fullname} email: {email}",
    )

    firstname, lastname = fullname.split(maxsplit=1)

    # If no step specified, run all steps (backward compatible)
    if step is None:
        debug_log(4, f"User {username}: Running all steps at once (no step parameter)")
        if configstruct.get("SKIP_GOOGLE_API") != "true":
            # Legacy all-at-once path: the emailed copy is the only way the
            # temp password reaches the user, so surface a mail failure.
            provision = _provision_google_account_and_notify(
                code, username, firstname, lastname, email
            )
            if provision["email_error"]:
                raise Exception(
                    f"Google account created but the one-time password email failed: {provision['email_error']}"
                )
        if not _solver_exists(username):
            conn, cursor = _cursor()
            cursor.execute(
                "INSERT INTO solver (name, fullname) VALUES (%s, %s)",
                (username, f"{firstname} {lastname}"),
            )
            conn.commit()
        conn, cursor = _cursor()
        cursor.execute("""DELETE FROM newuser WHERE code = %s""", (code,))
        conn.commit()
        debug_log(
            4,
            f"User {username}: All steps complete, temporary newuser entry deleted",
        )
        return {"status": "ok"}

    # Step 1: Validate code
    if step == "1":
        debug_log(
            4,
            f"User {username}: Step 1 - Validation complete",
        )
        return {"status": "ok", "step": 1, "operation": "new", "username": username}

    # Step 2: Create Google Workspace account
    if step == "2":
        if configstruct.get("SKIP_GOOGLE_API") == "true":
            debug_log(
                3,
                f"User {username}: Step 2 - Skipping Google account (SKIP_GOOGLE_API enabled)",
            )
            return {
                "status": "ok",
                "step": 2,
                "message": "Google account creation skipped",
                "skipped": True,
            }
        debug_log(4, f"User {username}: Step 2 - Creating new Google Workspace account")
        provision = _provision_google_account_and_notify(
            code, username, firstname, lastname, email
        )
        debug_log(4, f"User {username}: Step 2 - {provision['message']}")
        response = {
            "status": "ok",
            "step": 2,
            "message": provision["message"],
            "reissued": provision["reissued"],
            "cooldown": provision["cooldown"],
        }
        if provision["temp_password"]:
            # Same-session convenience only -- the email just sent is the
            # durable copy. Never logged (debug_log calls above redact it).
            response["temp_password"] = provision["temp_password"]
        if provision["email_error"]:
            response["email_error"] = provision["email_error"]
        return response

    # Step 3: Add to solver database
    if step == "3":
        debug_log(
            4,
            f"User {username}: Step 3 - Checking if solver already exists in Puzzleboss database",
        )
        if _solver_exists(username):
            debug_log(
                4,
                f"User {username}: Step 3 - Solver already exists in database, skipping",
            )
            return {
                "status": "ok",
                "step": 3,
                "message": "Skipped (solver already exists)",
                "skipped": True,
            }
        debug_log(
            4,
            f"User {username}: Step 3 - Adding to Puzzleboss solver database",
        )
        conn, cursor = _cursor()
        cursor.execute(
            "INSERT INTO solver (name, fullname) VALUES (%s, %s)",
            (username, f"{firstname} {lastname}"),
        )
        conn.commit()
        debug_log(4, f"User {username}: Step 3 - Added to solver database successfully")
        return {"status": "ok", "step": 3, "message": "Added to solver database"}

    # Step 4: Cleanup
    # Delete the temporary newuser entry (contains only the verification code now)
    if step == "4":
        debug_log(
            4,
            f"User {username}: Step 4 - Deleting temporary newuser entry from database",
        )
        conn, cursor = _cursor()
        cursor.execute("""DELETE FROM newuser WHERE code = %s""", (code,))
        conn.commit()
        debug_log(
            4,
            f"User {username}: Step 4 - Cleanup complete, account registration finished",
        )
        return {"status": "ok", "step": 4, "message": "Cleanup complete"}

    raise Exception(f"Invalid step: {step}")


@app.route("/deleteuser/<username>", endpoint="get_delete_account", methods=["GET"])
@swag_from("swag/getdeleteaccount.yaml", endpoint="get_delete_account", methods=["GET"])
@admin_token_gated
def delete_account(username):
    debug_log(4, f"start. username {username}")

    delete_pb_solver(username)
    debug_log(3, f"user {username} deleted from solver db")

    errmsg = delete_google_user(username)

    if errmsg != "OK":
        raise Exception(errmsg)

    debug_log(3, f"user {username} deleted from Google Workspace")
    return {"status": "ok"}


@app.route("/newusers", endpoint="get_new_users", methods=["GET"])
@swag_from("swag/getnewusers.yaml", endpoint="get_new_users", methods=["GET"])
@admin_token_gated
def get_new_users():
    """Return all pending account registrations from the newuser table.

    The verification `code` is deliberately never returned here: it is the
    sole credential GET /finishaccount/<code> needs to complete (or hijack)
    a signup, and this endpoint's callers (the admin accounts page) have no
    legitimate need to see it. `id` is what admin actions reference instead.
    """
    debug_log(4, "start")
    conn, cursor = _read_cursor()
    cursor.execute(
        "SELECT id, username, fullname, email, created_at FROM newuser ORDER BY created_at DESC"
    )
    rows = cursor.fetchall()
    return {"status": "ok", "newusers": rows}


@app.route(
    "/newusers/<int:new_user_id>", endpoint="delete_new_user", methods=["DELETE"]
)
@swag_from("swag/deletenewuser.yaml", endpoint="delete_new_user", methods=["DELETE"])
@admin_token_gated
def delete_new_user(new_user_id):
    """Delete a pending account registration by its id (not the verification code —
    see get_new_users for why the code never leaves the server)."""
    debug_log(4, f"start. id {new_user_id}")
    conn, cursor = _cursor()
    cursor.execute("DELETE FROM newuser WHERE id = %s", (int(new_user_id),))
    conn.commit()
    deleted = cursor.rowcount
    if deleted == 0:
        raise Exception(f"No pending account found with id {new_user_id}")
    debug_log(3, f"pending account with id {new_user_id} deleted")
    return {"status": "ok"}


@app.route("/privs", endpoint="get_all_privs", methods=["GET"])
@swag_from("swag/getprivs.yaml", endpoint="get_all_privs", methods=["GET"])
def get_all_privs():
    """Return all privilege records from the privs table."""
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT uid, puzztech, puzzleboss FROM privs")
        rows = cursor.fetchall()
    except Exception as e:
        raise Exception("Exception fetching all privs from database") from e

    debug_log(4, f"listed all privs ({len(rows)} rows)")
    return {"status": "ok", "privs": rows}


@app.route("/google/users", endpoint="get_google_users", methods=["GET"])
@swag_from("swag/getgoogleusers.yaml", endpoint="get_google_users", methods=["GET"])
@admin_token_gated
def get_google_users():
    """Return all Google Workspace user information. Gracefully empty if Google API is disabled."""
    debug_log(4, "start")

    if configstruct.get("SKIP_GOOGLE_API", "false") == "true":
        debug_log(3, "Google API disabled, returning empty user list")
        return {"status": "ok", "users": [], "google_disabled": True}

    try:
        from googleapiclient.discovery import build

        pbgooglelib.initadmin()
        userservice = build("admin", "directory_v1", credentials=pbgooglelib.admincreds)
        domain = configstruct["DOMAINNAME"]

        users = []
        page_token = None
        while True:
            results = (
                userservice.users()
                .list(
                    domain=domain,
                    maxResults=500,
                    pageToken=page_token,
                    projection="full",
                )
                .execute()
            )

            for user in results.get("users", []):
                primary = user.get("primaryEmail", "")
                username = (
                    primary.split("@")[0].lower() if "@" in primary else primary.lower()
                )
                name = user.get("name", {})
                users.append(
                    {
                        "username": username,
                        "primaryEmail": primary,
                        "givenName": name.get("givenName", ""),
                        "familyName": name.get("familyName", ""),
                        "fullName": name.get("fullName", ""),
                        "recoveryEmail": user.get("recoveryEmail", ""),
                        "suspended": user.get("suspended", False),
                        "creationTime": user.get("creationTime", ""),
                        "lastLoginTime": user.get("lastLoginTime", ""),
                        "isAdmin": user.get("isAdmin", False),
                        "orgUnitPath": user.get("orgUnitPath", ""),
                    }
                )

            page_token = results.get("nextPageToken")
            if not page_token:
                break

        debug_log(4, f"fetched {len(users)} Google Workspace users")
        return {"status": "ok", "users": users}
    except Exception as e:
        debug_log(1, f"Failed to fetch Google users: {e}")
        return {"status": "ok", "users": [], "error": str(e)}


@app.route("/deletepuzzle/<puzzlename>", endpoint="delete_puzzle", methods=["DELETE"])
@swag_from("swag/deletepuzzle.yaml", endpoint="delete_puzzle", methods=["DELETE"])
@admin_token_gated
def delete_puzzle(puzzlename):
    debug_log(4, f"start. delete puzzle named {puzzlename}")
    puzzid = get_puzzle_id_by_name(puzzlename)
    if puzzid == 0:
        debug_log(2, f"puzzle named {puzzlename} not found in system!")
        raise Exception("puzzle not found in system.")
    sheetid = get_puzzle_part(puzzid, "drive_id")["puzzle"]["drive_id"]

    if delete_puzzle_sheet(sheetid) != 0:
        debug_log(
            2,
            f"Puzzle id {puzzid} deletion request but sheet deletion failed! continuing. this may cause a mess!",
        )

    clear_puzzle_solvers(puzzid, mysql.connection)

    try:
        conn, cursor = _cursor()
        cursor.execute("DELETE from puzzle where id = %s", (puzzid,))
        conn.commit()
    except Exception as e:
        raise Exception(
            f"Puzzle deletion attempt for id {puzzid} name {puzzlename} failed in database operation."
        ) from e

    debug_log(2, f"puzzle id {puzzid} named {puzzlename} deleted from system!")

    # Invalidate the blob (structural change) and drop the puzzle's entry
    # from the write-through lastact hash.
    invalidate_cache_with_stats()
    lastact_delete(puzzid)

    return {"status": "ok"}


############### END REST calls section


def get_puzzle_id_by_name(name):
    """Look up a puzzle ID by name. Returns 0 if not found."""
    debug_log(4, f"start, called with (name): {name}")

    try:
        conn, cursor = _read_cursor()
        cursor.execute("SELECT id FROM puzzle WHERE name = %s LIMIT 1", (name,))
        rv = cursor.fetchone()["id"]
        debug_log(4, f"rv = {rv}")
    except Exception:
        debug_log(2, f"Puzzle name {name} not found in database.")
        return 0
    return rv


def update_puzzle_part_in_db(id, part, value, source="puzzleboss"):
    """Update a single puzzle field in the database via pblib."""
    conn, cursor = _cursor()
    pblib.update_puzzle_field(
        id, part, value, conn, source=source, solver_id=_acting_solver_id()
    )
    debug_log(4, f"puzzle {id} {part} updated in database")
    return 0


def get_puzzles_from_list(puzzle_ids):
    """Convert a comma-separated string of puzzle IDs to a list of puzzle dicts."""
    debug_log(4, f"start, called with: {puzzle_ids}")
    if not puzzle_ids:
        return []

    puzlist = puzzle_ids.split(",")
    puzarray = []
    for mypuz in puzlist:
        debug_log(4, f"fetching puzzle info for pid: {mypuz}")
        puzarray.append(get_one_puzzle(mypuz)["puzzle"])

    debug_log(4, f"puzzle list assembled is: {puzarray}")
    return puzarray


def get_last_activity_for_puzzle(id):
    """Get the most recent activity record for a puzzle."""
    debug_log(4, f"start, called with: {id}")
    conn = mysql.connection
    return pblib.get_last_activity_for_puzzle(id, conn)


def get_last_sheet_activity_for_puzzle(id):
    """Get the last 'revise' type activity for a puzzle (sheet edits only)."""
    debug_log(4, f"start, called with: {id}")
    conn = mysql.connection
    return pblib.get_last_sheet_activity_for_puzzle(id, conn)


def get_last_activity_for_solver(id):
    """Get the most recent activity record for a solver."""
    debug_log(4, f"start, called with: {id}")
    conn = mysql.connection
    return pblib.get_last_activity_for_solver(id, conn)


def set_new_activity_for_puzzle(id, actstruct):
    """Log a caller-specified activity entry. Raises on any failure.

    Unlike other activity logging (which is fire-and-forget), this endpoint
    is the explicit "write an activity row" API — if it fails, the caller
    needs to know.
    """
    debug_log(4, f"start, called for puzzle id {id} with: {actstruct}")

    try:
        solver_id = actstruct["solver_id"]
        source = actstruct["source"]
        activity_type = actstruct["type"]
    except Exception as e:
        raise Exception(
            f"Malformed activity dict. Needs solver_id, source, type. Got: {actstruct}"
        ) from e

    if not pblib.log_activity(id, activity_type, solver_id, source, mysql.connection):
        raise Exception(f"Failed to log activity for puzzle {id}")

    debug_log(3, f"Updated activity for puzzle id {id}")


def delete_pb_solver(username):
    """Delete a solver from the database by username."""
    debug_log(4, f"start, called with username {username}")

    conn, cursor = _cursor()
    cursor.execute("DELETE from solver where name = %s", (username,))
    conn.commit()
    return 0


def _get_validated_history(puzzle_id):
    """Parse request, validate puzzle+solver, return (solver_id, history, conn, cursor)."""
    data = request.get_json()
    solver_id = int(data["solver_id"])  # Normalize to int

    mypuzzle = get_one_puzzle(puzzle_id)
    if "status" not in mypuzzle or mypuzzle["status"] != "ok":
        raise Exception(f"Error looking up puzzle {puzzle_id}")
    mysolver = get_one_solver(solver_id)
    if "status" not in mysolver or mysolver["status"] != "ok":
        raise Exception(f"Error looking up solver {solver_id}")

    conn, cursor = _cursor()
    # Row lock held until the caller commits, so concurrent history edits
    # (and assignments, which also append to solver_history) serialize.
    cursor.execute(
        "SELECT solver_history FROM puzzle WHERE id = %s FOR UPDATE", (puzzle_id,)
    )
    history_str = cursor.fetchone()["solver_history"] or json.dumps({"solvers": []})
    return solver_id, json.loads(history_str), conn, cursor


@app.route(
    "/puzzles/<id>/history/add", endpoint="add_solver_to_history", methods=["POST"]
)
@swag_from(
    "swag/addsolvertohistory.yaml", endpoint="add_solver_to_history", methods=["POST"]
)
def add_solver_to_history(id):
    debug_log(4, f"start. id: {id}")
    solver_id, history, conn, cursor = _get_validated_history(id)

    existing_ids = [s["solver_id"] for s in history["solvers"]]
    if solver_id not in existing_ids:
        history["solvers"].append({"solver_id": solver_id})
        cursor.execute(
            "UPDATE puzzle SET solver_history = %s WHERE id = %s",
            (json.dumps(history), id),
        )
        conn.commit()
        debug_log(3, f"Added solver {solver_id} to history for puzzle {id}")
    else:
        conn.commit()  # release the row lock
        debug_log(3, f"Solver {solver_id} already in history for puzzle {id}")

    return {"status": "ok"}


@app.route(
    "/puzzles/<id>/history/remove",
    endpoint="remove_solver_from_history",
    methods=["POST"],
)
@swag_from(
    "swag/removesolverfromhistory.yaml",
    endpoint="remove_solver_from_history",
    methods=["POST"],
)
def remove_solver_from_history(id):
    debug_log(4, f"start. id: {id}")
    solver_id, history, conn, cursor = _get_validated_history(id)

    history["solvers"] = [s for s in history["solvers"] if s["solver_id"] != solver_id]
    cursor.execute(
        "UPDATE puzzle SET solver_history = %s WHERE id = %s",
        (json.dumps(history), id),
    )
    conn.commit()
    debug_log(3, f"Removed solver {solver_id} from history for puzzle {id}")

    return {"status": "ok"}


@app.route("/cache/invalidate", endpoint="cache_invalidate", methods=["POST"])
@swag_from(
    "swag/postcacheinvalidate.yaml", endpoint="cache_invalidate", methods=["POST"]
)
def force_cache_invalidate():
    """Force invalidation of all caches"""
    debug_log(3, "Cache invalidation requested")
    try:
        invalidate_cache_with_stats()
        return {"status": "ok", "message": "Cache invalidated successfully"}
    except Exception as e:
        debug_log(1, f"Error invalidating cache: {str(e)}")
        return {"status": "error", "error": str(e)}, 500


# Hunt CSV archives (written to S3 by scripts/reset-hunt.py at each reset).
# Only these two files are ever exposed: the .sql.gz dumps sitting beside them
# in the same prefix carry SERVICE_ACCOUNT_JSON and the whole config table, and
# must never be reachable from the web tier. The task role is scoped to
# *.csv.gz as well, so this allowlist is the second of two gates.
BACKUP_BUCKET = "puzzleboss-hunt-backups"
BACKUP_PREFIX = "db/"
DOWNLOADABLE_BACKUP_FILES = frozenset({"puzzle_view.csv", "activity.csv"})
BACKUP_TIMESTAMP_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _s3_client():
    import boto3

    return boto3.client("s3", region_name=os.environ.get("AWS_REGION", "us-east-1"))


@app.route("/backups", endpoint="list_backups", methods=["GET"])
@swag_from("swag/getbackups.yaml", endpoint="list_backups", methods=["GET"])
@admin_token_gated
def list_backups():
    """List the hunt CSV archives available for download."""
    debug_log(4, "start")
    try:
        paginator = _s3_client().get_paginator("list_objects_v2")
        sets = {}
        for page in paginator.paginate(Bucket=BACKUP_BUCKET, Prefix=BACKUP_PREFIX):
            for obj in page.get("Contents", []):
                parts = obj["Key"].split("/")
                if len(parts) != 3:
                    continue
                _, timestamp, filename = parts
                if not filename.endswith(".csv.gz"):
                    continue
                base = filename[: -len(".gz")]
                if base not in DOWNLOADABLE_BACKUP_FILES:
                    continue
                sets.setdefault(timestamp, []).append(
                    {
                        "name": base,
                        "compressed_bytes": obj["Size"],
                        "last_modified": obj["LastModified"].isoformat(),
                    }
                )
    except Exception as e:
        debug_log(1, f"Failed to list hunt archives: {e}")
        return {"status": "error", "error": f"Could not list backups: {e}"}, 500

    backups = [
        {"timestamp": ts, "files": sorted(files, key=lambda f: f["name"])}
        for ts, files in sorted(sets.items(), reverse=True)
    ]
    debug_log(4, f"found {len(backups)} hunt archive sets")
    return {"status": "ok", "backups": backups}


@app.route("/backups/<timestamp>/<filename>", endpoint="get_backup", methods=["GET"])
@swag_from("swag/getbackupfile.yaml", endpoint="get_backup", methods=["GET"])
@admin_token_gated
def get_backup(timestamp, filename):
    """Stream one archived CSV, decompressed, as a download."""
    debug_log(4, f"start for {timestamp}/{filename}")
    if filename not in DOWNLOADABLE_BACKUP_FILES:
        return {"status": "error", "error": "Not a downloadable archive file"}, 404
    if not BACKUP_TIMESTAMP_RE.match(timestamp):
        return {"status": "error", "error": "Invalid backup timestamp"}, 400

    import gzip

    key = f"{BACKUP_PREFIX}{timestamp}/{filename}.gz"
    try:
        obj = _s3_client().get_object(Bucket=BACKUP_BUCKET, Key=key)
        body = gzip.decompress(obj["Body"].read())
    except Exception as e:
        debug_log(2, f"Failed to fetch hunt archive {key}: {e}")
        return {"status": "error", "error": f"Could not read {filename}: {e}"}, 404

    debug_log(
        3,
        f"hunt archive downloaded: {key} ({len(body)} bytes) by "
        f"{request.headers.get('X-Remote-User') or 'unknown'}",
    )
    return Response(
        body,
        mimetype="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="{timestamp}-{filename}"',
        },
    )


@app.route("/cache/flush", endpoint="cache_flush", methods=["POST"])
@swag_from("swag/postcacheflush.yaml", endpoint="cache_flush", methods=["POST"])
def force_cache_flush():
    """Drop everything in Redis that derives from the database: the /all
    blob and the lastact hash. Both rebuild on the next /all request."""
    debug_log(3, "Full cache flush requested")
    try:
        invalidate_cache_with_stats()
        lastact_flush()
        return {"status": "ok", "message": "Cache blob and lastact hash flushed"}
    except Exception as e:
        debug_log(1, f"Error flushing cache: {str(e)}")
        return {"status": "error", "error": str(e)}, 500


@app.route("/migrate", endpoint="migrate_list", methods=["GET"])
@swag_from("swag/getmigrations.yaml", endpoint="migrate_list", methods=["GET"])
def list_migrations():
    """List all available data migrations."""
    from migrations import get_all_migrations

    return {"status": "ok", "migrations": get_all_migrations()}


@app.route("/migrate/<name>", endpoint="migrate_run", methods=["POST"])
@swag_from("swag/postmigration.yaml", endpoint="migrate_run", methods=["POST"])
@admin_token_gated
def run_migration(name):
    """Run a named data migration."""
    from migrations import run_migration as _run

    debug_log(3, f"Running migration: {name}")
    try:
        success, message = _run(name, mysql.connection)
        if success:
            debug_log(3, f"Migration {name} succeeded: {message}")
            return {"status": "ok", "message": message}
        else:
            debug_log(1, f"Migration {name} failed: {message}")
            return {"status": "error", "error": message}, 404
    except Exception as e:
        debug_log(1, f"Migration {name} error: {e}")
        return {"status": "error", "error": str(e)}, 500


@app.route("/activity", endpoint="activity", methods=["GET"])
@swag_from("swag/getactivity.yaml", endpoint="activity", methods=["GET"])
def get_all_activities():
    """Get activity counts by type and puzzle timing information."""
    try:
        conn, cursor = _read_cursor()

        # Get activity counts by type and source
        cursor.execute("""
            SELECT type, source, COUNT(*) as count
            FROM activity
            GROUP BY type, source
            """)
        activities = cursor.fetchall()

        # Get puzzle solve timing information
        cursor.execute("""
            SELECT
                COUNT(DISTINCT a1.puzzle_id) as total_solves,
                SUM(TIMESTAMPDIFF(SECOND, a2.time, a1.time)) as total_solve_time
            FROM activity a1
            JOIN activity a2 ON a1.puzzle_id = a2.puzzle_id AND a2.type = 'create'
            WHERE a1.type = 'solve'
            """)
        solve_timing = cursor.fetchone()

        # Get open puzzles timing information
        cursor.execute("""
            SELECT
                COUNT(DISTINCT p.id) as total_open,
                SUM(TIMESTAMPDIFF(SECOND, a.time, NOW())) as total_open_time
            FROM puzzle p
            JOIN activity a ON p.id = a.puzzle_id AND a.type = 'create'
            WHERE p.status != 'Solved' AND p.status != '[hidden]'
            """)
        open_timing = cursor.fetchone()

        # Get time since last solve
        cursor.execute("""
            SELECT TIMESTAMPDIFF(SECOND, time, NOW()) as seconds_since_last_solve
            FROM activity
            WHERE type = 'solve'
            ORDER BY time DESC
            LIMIT 1
            """)
        last_solve = cursor.fetchone()

        cursor.close()

        # Build nested dict: {type: {source: count, ...}, ...}
        activity_counts = {}
        for row in activities:
            t = row["type"]
            s = row["source"]
            if t not in activity_counts:
                activity_counts[t] = {}
            activity_counts[t][s] = row["count"]

        return {
            "status": "ok",
            "activity": activity_counts,
            "puzzle_solves_timer": {
                "total_solves": solve_timing["total_solves"] or 0,
                "total_solve_time_seconds": solve_timing["total_solve_time"] or 0,
            },
            "open_puzzles_timer": {
                "total_open": open_timing["total_open"] or 0,
                "total_open_time_seconds": open_timing["total_open_time"] or 0,
            },
            "seconds_since_last_solve": (
                last_solve["seconds_since_last_solve"] if last_solve else None
            ),
        }
    except Exception as e:
        debug_log(1, f"Exception in getting activity counts: {e}")
        return {"status": "error", "error": str(e)}, 500


# ============================================================================
# Activity Search Endpoint
# ============================================================================


@app.route("/activitysearch", endpoint="activitysearch", methods=["GET"])
@swag_from("swag/getactivitysearch.yaml", endpoint="activitysearch", methods=["GET"])
def activity_search():
    """Search activity log with filters for type, source, solver, and puzzle."""
    VALID_TYPES = {
        "create",
        "revise",
        "comment",
        "interact",
        "solve",
        "change",
        "status",
        "assignment",
    }
    VALID_SOURCES = set(
        s.strip()
        for s in configstruct.get(
            "ACTIVITY_SOURCES", "puzzleboss,bigjimmybot,discord"
        ).split(",")
        if s.strip()
    )

    try:
        # Parse query parameters
        types_param = request.args.get("types", "")
        sources_param = request.args.get("sources", "")
        solver_id = request.args.get("solver_id", "")
        puzzle_id = request.args.get("puzzle_id", "")
        limit_param = request.args.get("limit", "50")

        # Validate limit
        try:
            limit = int(limit_param)
        except ValueError:
            return {"status": "error", "error": "limit must be an integer"}, 400
        if limit not in (50, 100, 200, 500):
            return {
                "status": "error",
                "error": "limit must be 50, 100, 200, or 500",
            }, 400

        # Build WHERE clause dynamically
        conditions = []
        params = []

        if types_param:
            requested_types = [t.strip() for t in types_param.split(",") if t.strip()]
            valid = [t for t in requested_types if t in VALID_TYPES]
            if not valid:
                return {"status": "error", "error": "No valid types specified"}, 400
            placeholders = ",".join(["%s"] * len(valid))
            conditions.append(f"a.type IN ({placeholders})")
            params.extend(valid)

        if sources_param:
            requested_sources = [
                s.strip() for s in sources_param.split(",") if s.strip()
            ]
            valid = [s for s in requested_sources if s in VALID_SOURCES]
            if not valid:
                return {"status": "error", "error": "No valid sources specified"}, 400
            placeholders = ",".join(["%s"] * len(valid))
            conditions.append(f"a.source IN ({placeholders})")
            params.extend(valid)

        if solver_id:
            try:
                solver_id_int = int(solver_id)
            except ValueError:
                return {"status": "error", "error": "solver_id must be an integer"}, 400
            conditions.append("a.solver_id = %s")
            params.append(solver_id_int)

        if puzzle_id:
            try:
                puzzle_id_int = int(puzzle_id)
            except ValueError:
                return {"status": "error", "error": "puzzle_id must be an integer"}, 400
            conditions.append("a.puzzle_id = %s")
            params.append(puzzle_id_int)

        where_clause = " AND ".join(conditions) if conditions else "1=1"
        params.append(limit + 1)

        conn, cursor = _read_cursor()
        cursor.execute(
            f"""
            SELECT a.id, a.time, a.type, a.source, a.puzzle_id, a.solver_id,
                   p.name AS puzzle_name, s.name AS solver_name
            FROM activity a
            LEFT JOIN puzzle p ON a.puzzle_id = p.id
            LEFT JOIN solver s ON a.solver_id = s.id
            WHERE {where_clause}
            ORDER BY a.time DESC
            LIMIT %s
            """,
            tuple(params),
        )
        rows = cursor.fetchall()
        cursor.close()

        # Format results
        results = []
        for row in rows:
            results.append(
                {
                    "id": row["id"],
                    "time": row["time"].isoformat() if row["time"] else None,
                    "type": row["type"],
                    "source": row["source"],
                    "puzzle_id": row["puzzle_id"],
                    "puzzle_name": row["puzzle_name"],
                    "solver_id": row["solver_id"],
                    "solver_name": row["solver_name"],
                }
            )

        has_more = len(results) > limit
        if has_more:
            results = results[:limit]

        return {
            "status": "ok",
            "activity": results,
            "count": len(results),
            "has_more": has_more,
        }

    except Exception as e:
        debug_log(1, f"Exception in activity search: {e}")
        return {"status": "error", "error": str(e)}, 500


# ============================================================================
# LLM Query Endpoint - Natural language queries about hunt status
# ============================================================================


@app.route("/v1/query", endpoint="llm_query", methods=["POST"])
@swag_from("swag/postquery.yaml", endpoint="llm_query", methods=["POST"])
def llm_query():
    """
    Natural language query endpoint powered by Google Gemini.
    Accepts a text query and returns a natural language response about hunt status.
    Stateless: a caller that wants a conversation sends the earlier turns in "history".
    Not exposed directly: callers are puzzcord and the PuzzBot page via the PHP proxy.
    """
    if not GEMINI_AVAILABLE:
        return {
            "status": "error",
            "error": "Google Generative AI SDK not installed",
        }, 503

    # Check for API key in database config
    api_key = configstruct.get("GEMINI_API_KEY", "")
    if not api_key:
        return {
            "status": "error",
            "error": "GEMINI_API_KEY not configured in database",
        }, 503

    # Parse request
    data = request.get_json()
    if not data or "text" not in data:
        return {"status": "error", "error": "Missing 'text' field in request"}, 400

    user_id = data.get("user_id", "unknown")
    query_text = data.get("text", "")

    # Restricted sources (the operations runbooks) are only opened to a query
    # the PHP tier vouches for: it sets "restricted" and attaches the internal
    # token only after its own puzztech check. The flag alone, from any other
    # caller, does nothing.
    allow_restricted = data.get("restricted") is True and internal_token_valid(
        request.headers.get("X-PB-Internal-Token")
    )

    # Optional earlier turns of the conversation (held by the caller)
    try:
        history = llm_normalize_history(data.get("history"))
    except ValueError as e:
        return {"status": "error", "error": str(e)}, 400

    # Get system instruction from config (required for LLM to be enabled)
    system_instruction = configstruct.get("GEMINI_SYSTEM_INSTRUCTION", "")
    if not system_instruction:
        return {
            "status": "error",
            "error": "GEMINI_SYSTEM_INSTRUCTION not configured in database",
        }, 503

    # Get model from config (required for LLM to be enabled)
    model = configstruct.get("GEMINI_MODEL", "")
    if not model:
        return {
            "status": "error",
            "error": "GEMINI_MODEL not configured in database",
        }, 503

    # Get database cursor for the library
    conn, cursor = _cursor()

    # Process the query using the LLM library
    # Uses cached data when available, falls back to DB
    result = llm_process_query(
        query_text=query_text,
        api_key=api_key,
        system_instruction=llm_with_api_reference(
            system_instruction, configstruct.get("DOMAINNAME")
        ),
        model=model,
        get_all_data_fn=_get_all_with_cache,
        cursor=cursor,
        user_id=user_id,
        get_last_sheet_activity_fn=get_last_sheet_activity_for_puzzle,
        get_puzzle_id_by_name_fn=get_puzzle_id_by_name,
        get_one_puzzle_fn=get_one_puzzle,
        get_one_solver_fn=get_one_solver,
        get_tag_id_by_name_fn=get_tag_id_by_name,
        get_puzzles_by_tag_id_fn=get_puzzles_by_tag_id,
        wiki_chromadb_path=configstruct.get("WIKI_CHROMADB_PATH", ""),
        embedding_model=configstruct.get("GEMINI_EMBEDDING_MODEL"),
        history=history,
        thinking_level=configstruct.get("GEMINI_THINKING_LEVEL"),
        allow_restricted=allow_restricted,
    )

    if result.get("status") == "error":
        return result, 500

    return result


# ==========================================
# HINT QUEUE ENDPOINTS
# ==========================================


@app.route("/hints", endpoint="gethints", methods=["GET"])
@swag_from("swag/gethints.yaml", endpoint="gethints", methods=["GET"])
def get_hints():
    """Get all active (queued) hint requests, ordered by queue position.
    With ?history=1, also the answered ones, newest first, as "answered"."""
    debug_log(4, "start")
    want_history = request.args.get("history") == "1"
    try:
        conn, cursor = _read_cursor()
        cursor.execute(_HINT_QUERY)
        rows = cursor.fetchall()
        hints = [_format_hint_row(row) for row in rows]
        answered = None
        if want_history:
            cursor.execute(_HINT_HISTORY_QUERY)
            answered = [_format_hint_row(row) for row in cursor.fetchall()]
    except Exception as e:
        raise Exception(f"Exception fetching hints from database: {e}")

    debug_log(4, f"fetched {len(hints)} active hints")
    result = {"status": "ok", "hints": hints}
    if answered is not None:
        result["answered"] = answered
    return result


@app.route("/hints", endpoint="posthint", methods=["POST"])
@swag_from("swag/posthint.yaml", endpoint="posthint", methods=["POST"])
def create_hint():
    """Submit a new hint request, adds to end of queue"""
    debug_log(4, "start")
    try:
        data = request.get_json()
        puzzle_id = data["puzzle_id"]
        solver = data["solver"]
        request_text = data["request_text"]
    except (TypeError, KeyError):
        return {
            "status": "error",
            "error": "Missing required fields: puzzle_id, solver, request_text",
        }, 400

    if not request_text or not request_text.strip():
        return {"status": "error", "error": "request_text must be non-empty"}, 400

    try:
        conn, cursor = _cursor()
        # Locking the puzzle row serialises two requests for the same puzzle,
        # so the check below cannot be raced.
        cursor.execute("SELECT id FROM puzzle WHERE id = %s FOR UPDATE", (puzzle_id,))
        if not cursor.fetchone():
            debug_log(3, f"Puzzle {puzzle_id} not found for hint creation")
            return {"status": "error", "error": f"Puzzle {puzzle_id} not found"}, 404

        # One open hint per puzzle: a second request while one is queued, ready
        # or with HQ would only be a duplicate. Once it is answered, a new
        # request (a follow-up) is fine.
        cursor.execute(
            "SELECT id FROM hint WHERE puzzle_id = %s AND status IN "
            + _HINT_ACTIVE_STATES
            + " ORDER BY id LIMIT 1",
            (puzzle_id,),
        )
        existing = cursor.fetchone()
        if existing:
            conn.rollback()
            debug_log(
                3,
                f"Hint for puzzle {puzzle_id} refused: hint {existing['id']} is still open",
            )
            return {
                "status": "error",
                "error": f"This puzzle already has a hint request in the queue (#{existing['id']}). "
                "Wait for HQ to answer it before asking again.",
                "existing_hint": existing["id"],
            }, 409

        cursor.execute(
            "SELECT COALESCE(MAX(queue_position), 0) + 1 AS next_pos FROM hint WHERE status IN "
            + _HINT_ACTIVE_STATES
        )
        next_pos = cursor.fetchone()["next_pos"]

        initial_status = "ready" if next_pos == 1 else "queued"
        cursor.execute(
            """INSERT INTO hint (puzzle_id, solver, queue_position, request_text, status)
               VALUES (%s, %s, %s, %s, %s)""",
            (puzzle_id, solver, next_pos, request_text.strip(), initial_status),
        )
        conn.commit()
        new_id = cursor.lastrowid
    except Exception as e:
        debug_log(1, f"Error creating hint: {e}")
        raise Exception(f"Exception creating hint: {e}")

    invalidate_cache_with_stats()
    debug_log(3, f"Created hint {new_id} for puzzle {puzzle_id} at position {next_pos}")
    return {"status": "ok", "hint": {"id": new_id, "queue_position": next_pos}}


@app.route("/hints/count", endpoint="gethintcount", methods=["GET"])
@swag_from("swag/gethintcount.yaml", endpoint="gethintcount", methods=["GET"])
def get_hint_count():
    """Return the count of active (queued) hints"""
    debug_log(4, "start")
    try:
        conn, cursor = _read_cursor()
        cursor.execute(
            "SELECT COUNT(*) AS count FROM hint WHERE status IN " + _HINT_ACTIVE_STATES
        )
        row = cursor.fetchone()
    except Exception as e:
        raise Exception(f"Exception counting hints: {e}")

    return {"status": "ok", "count": row["count"]}


@app.route("/hints/<int:id>/answer", endpoint="answerhint", methods=["POST"])
@swag_from("swag/answerhint.yaml", endpoint="answerhint", methods=["POST"])
def answer_hint(id):
    """Mark a hint as answered and promote remaining active hints"""
    debug_log(4, f"start with hint id: {id}")
    try:
        conn, cursor = _cursor()
        cursor.execute(
            "SELECT id, queue_position FROM hint WHERE id = %s AND status IN "
            + _HINT_ACTIVE_STATES,
            (id,),
        )
        hint = cursor.fetchone()
        if not hint:
            debug_log(3, f"Hint {id} not found or already answered")
            return {
                "status": "error",
                "error": f"Hint {id} not found or already answered",
            }, 404

        answered_pos = hint["queue_position"]

        cursor.execute(
            "UPDATE hint SET status = 'answered', answered_at = NOW(), queue_position = 0 WHERE id = %s",
            (id,),
        )

        cursor.execute(
            "UPDATE hint SET queue_position = queue_position - 1 WHERE status IN "
            + _HINT_ACTIVE_STATES
            + " AND queue_position > %s",
            (answered_pos,),
        )
        _promote_top_hint(cursor)
        conn.commit()
    except Exception as e:
        debug_log(1, f"Error answering hint {id}: {e}")
        raise Exception(f"Exception answering hint {id}: {e}")

    invalidate_cache_with_stats()
    debug_log(3, f"Hint {id} answered, remaining hints promoted")
    return {"status": "ok", "message": f"Hint {id} answered"}


@app.route("/hints/<int:id>/demote", endpoint="demotehint", methods=["POST"])
@swag_from("swag/demotehint.yaml", endpoint="demotehint", methods=["POST"])
def demote_hint(id):
    """Swap a hint with the one below it in the queue. Resets ready/submitted back to queued."""
    debug_log(4, f"start with hint id: {id}")
    try:
        conn, cursor = _cursor()
        cursor.execute(
            "SELECT id, queue_position, status FROM hint WHERE id = %s AND status IN "
            + _HINT_ACTIVE_STATES,
            (id,),
        )
        hint = cursor.fetchone()
        if not hint:
            debug_log(3, f"Hint {id} not found or already answered")
            return {
                "status": "error",
                "error": f"Hint {id} not found or already answered",
            }, 404

        current_pos = hint["queue_position"]

        cursor.execute(
            "SELECT id FROM hint WHERE status IN "
            + _HINT_ACTIVE_STATES
            + " AND queue_position = %s",
            (current_pos + 1,),
        )
        below = cursor.fetchone()
        if not below:
            debug_log(3, f"Hint {id} is already at the bottom of the queue")
            return {
                "status": "error",
                "error": f"Hint {id} is already at the bottom of the queue",
            }, 400

        cursor.execute(
            "UPDATE hint SET queue_position = %s WHERE id = %s",
            (current_pos + 1, id),
        )
        cursor.execute(
            "UPDATE hint SET queue_position = %s WHERE id = %s",
            (current_pos, below["id"]),
        )
        # Reset demoted hint to queued (it's no longer at top)
        if hint["status"] in ("ready", "submitted"):
            cursor.execute(
                "UPDATE hint SET status = 'queued', submitted_at = NULL WHERE id = %s",
                (id,),
            )
        _promote_top_hint(cursor)
        conn.commit()
    except Exception as e:
        debug_log(1, f"Error demoting hint {id}: {e}")
        raise Exception(f"Exception demoting hint {id}: {e}")

    invalidate_cache_with_stats()
    debug_log(3, f"Hint {id} demoted from position {current_pos} to {current_pos + 1}")
    return {"status": "ok", "message": f"Hint {id} demoted"}


@app.route("/hints/<int:id>/submit", endpoint="submithint", methods=["POST"])
@swag_from("swag/submithint.yaml", endpoint="submithint", methods=["POST"])
def submit_hint(id):
    """Mark a ready hint as submitted to HQ"""
    debug_log(4, f"start with hint id: {id}")
    try:
        conn, cursor = _cursor()
        cursor.execute(
            "SELECT id, queue_position, status FROM hint WHERE id = %s AND status = 'ready'",
            (id,),
        )
        hint = cursor.fetchone()
        if not hint:
            debug_log(3, f"Hint {id} not found or not in 'ready' state")
            return {
                "status": "error",
                "error": f"Hint {id} not found or not in 'ready' state",
            }, 404

        cursor.execute(
            "UPDATE hint SET status = 'submitted', submitted_at = NOW() WHERE id = %s",
            (id,),
        )
        conn.commit()
    except Exception as e:
        debug_log(1, f"Error submitting hint {id}: {e}")
        raise Exception(f"Exception submitting hint {id}: {e}")

    invalidate_cache_with_stats()
    debug_log(3, f"Hint {id} submitted to HQ")
    return {"status": "ok", "message": f"Hint {id} submitted to HQ"}


@app.route("/hints/<int:id>", endpoint="deletehint", methods=["DELETE"])
@swag_from("swag/deletehint.yaml", endpoint="deletehint", methods=["DELETE"])
def delete_hint(id):
    """Remove a hint request from the queue and reorder remaining"""
    debug_log(4, f"start with hint id: {id}")
    try:
        conn, cursor = _cursor()
        cursor.execute(
            "SELECT id, queue_position, status FROM hint WHERE id = %s",
            (id,),
        )
        hint = cursor.fetchone()
        if not hint:
            debug_log(3, f"Hint {id} not found for deletion")
            return {"status": "error", "error": f"Hint {id} not found"}, 404

        deleted_pos = hint["queue_position"]
        was_active = hint["status"] in ("queued", "ready", "submitted")

        cursor.execute("DELETE FROM hint WHERE id = %s", (id,))

        if was_active and deleted_pos > 0:
            cursor.execute(
                "UPDATE hint SET queue_position = queue_position - 1 WHERE status IN "
                + _HINT_ACTIVE_STATES
                + " AND queue_position > %s",
                (deleted_pos,),
            )
        _promote_top_hint(cursor)
        conn.commit()
    except Exception as e:
        debug_log(1, f"Error deleting hint {id}: {e}")
        raise Exception(f"Exception deleting hint {id}: {e}")

    invalidate_cache_with_stats()
    debug_log(3, f"Hint {id} deleted")
    return {"status": "ok", "message": f"Hint {id} deleted"}


if __name__ == "__main__":
    if initdrive() != 0:
        debug_log(0, "Startup google drive initialization failed.")
        sys.exit(255)
    else:
        debug_log(
            3,
            f"Authenticated to google drive. Existing drive folder {configstruct['HUNT_FOLDER_NAME']} found with id {pblib.huntfolderid}.",
        )
    app.run()
