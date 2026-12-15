"""
BigJimmy Bot - Sheet activity tracking and solver assignment.

This bot monitors Google Sheets for puzzle-solving activity and automatically
assigns solvers to puzzles based on their edits. Supports both modern hidden
sheet tracking (via Apps Script) and legacy Revisions API tracking.

Uses direct database access via pblib functions (no HTTP API dependency).
"""

import sys
import time
import datetime
import threading
import queue
import gc
import resource
from typing import Optional, Dict, Any, List

# Explicit imports instead of wildcard
from pblib import (
    debug_log,
    config,
    configstruct,
    refresh_config,
    create_db_connection,
    get_solver_by_name_from_db,
    get_solver_by_id_from_db,
    get_last_sheet_activity_for_puzzle,
    get_last_activity_for_puzzle,
    log_activity,
    assign_solver_to_puzzle,
    update_puzzle_field,
    SOLVER_WORK_ACTIVITY_TYPES,
    update_botstat,
    get_all_rounds_with_puzzles,
    record_sheet_activation_stats,
)
from pbgooglelib import (
    get_puzzle_sheet_info_activity,
    get_puzzle_sheet_info_legacy,
    repair_activity_sheet,
    get_quota_failure_count,
    initdrive,
    try_activate_puzzle_sheet,
    ACTIVATION_ACTIVATED,
    ACTIVATION_RATE_LIMITED,
)
import pblib

# Module-level constants and state
EXIT_FLAG = 0
# Queue is thread-safe on its own; no lock may ever be held around a
# blocking put()/get() (a full queue + a lock the workers need = deadlock).
WORK_QUEUE = queue.Queue(300)
THREAD_COUNTER = 0
THREADS = []
LOOP_ITERATIONS_TOTAL = 0

# Track consecutive _pb_activity failures per drive_id for skip/repair logic.
# Only failures that point at the sheet itself count: a transient error
# (5xx, network, quota) is counted only while other sheets are reading fine,
# so a Google outage can't trigger a tab rebuild across the whole hunt.
_sheet_failure_counts: Dict[str, int] = {}
_sheet_skip_until: Dict[str, float] = {}  # drive_id -> time.monotonic() deadline
_REPAIR_AFTER_FAILURES = 3  # Attempt repair after this many consecutive failures
_SKIP_AFTER_FAILURES = 6  # Then back off: skip the sheet for a cooldown
_SKIP_COOLDOWN_SECONDS = 1800  # before trying it again
_GOOGLE_HEALTHY_WINDOW_SECONDS = (
    300  # "other sheets are reading fine" = a success this recent
)
# time.monotonic() of the last successful _pb_activity read, None until one
# succeeds. Not 0.0: monotonic() counts from boot, so 0.0 looks recent for the
# first few minutes after a task starts.
_last_activity_read_ok: Optional[float] = None


# Self-healing tracker activation (see _retry_sheet_activations). A sheet
# whose Apps Script activation failed (usually Google's per-user limit on
# projects.create) is left on the quota-heavy Revisions API with
# sheetenabled=0; bigjimmy retries a few per pass, backing off hard after a
# 429 so it never hammers a quota that is already refusing.
_ACTIVATION_RETRIES_PER_PASS_DEFAULT = (
    2  # config BIGJIMMY_ACTIVATION_RETRIES_PER_PASS; 0 = off
)
_ACTIVATION_RATE_LIMIT_BACKOFF_BASE = 300  # first pause after a 429 (5 min) ...
_ACTIVATION_RATE_LIMIT_BACKOFF_MAX = 3600  # ... doubling up to an hour
_ACTIVATION_PUZZLE_BACKOFF_BASE = (
    600  # a sheet that fails for another reason: 10 min ...
)
_ACTIVATION_PUZZLE_BACKOFF_MAX = 6 * 3600  # ... doubling up to 6 hours
_activation_backoff_until: float = 0.0  # time.monotonic() before which no retries start
_activation_backoff_seconds: float = 0.0  # current global backoff step (0 = none)
_activation_puzzle_retry_after: Dict[int, float] = {}  # puzzle id -> monotonic deadline
_activation_puzzle_failures: Dict[int, int] = {}  # puzzle id -> consecutive failures


# ── Database Connection ───────────────────────────────────────────────

# Thread-local storage for database connections
_thread_local = threading.local()


def _get_db_connection():
    """Get or create a thread-local database connection.

    Returns a MySQLdb connection with DictCursor. Each thread gets its own
    connection, cached in thread-local storage. Uses pblib.create_db_connection()
    for consistent connection parameters across the codebase.
    """
    conn = getattr(_thread_local, "db_conn", None)
    if conn is not None:
        try:
            conn.ping()  # Check if connection is alive (no args — avoids deprecated MYSQL_OPT_RECONNECT)
            return conn
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            _thread_local.db_conn = None

    conn = create_db_connection()
    _thread_local.db_conn = conn
    return conn


# ── Solver Lookup ───────────────────────────────────────────────────────


def _get_solver_id(identifier: str, match_type: str = "name") -> int:
    """
    Look up solver ID by name or email via direct database query.

    Args:
        identifier: Solver name or email address
        match_type: 'name' for direct name match, 'email' to extract username from email

    Returns:
        Solver ID on success, 0 if not found
    """
    # Extract username from email if needed
    if match_type == "email":
        username = identifier.split("@")[0].lower()
    else:
        username = identifier.lower()

    debug_log(
        4, f"Looking up solver by {match_type}: {identifier} (username: {username})"
    )

    try:
        conn = _get_db_connection()
        solver = get_solver_by_name_from_db(username, conn)
        if solver is None:
            debug_log(4, f"Solver {username} not found in database")
            return 0
        debug_log(4, f"Found solver {username} with id: {solver['id']}")
        return solver["id"]
    except Exception as e:
        debug_log(2, f"Error looking up solver {username}: {e}")
        return 0


# ── Timestamp Parsing ───────────────────────────────────────────────────


def _parse_revision_timestamp(revision_time: str) -> int:
    """
    Parse Google Revisions API timestamp to Unix timestamp.

    Truncated to whole seconds because activity.time is a DATETIME with no
    fractional part: an edit at 100.4 is stored as 100, and a float 100.4
    would then compare newer than its own stored row on every poll and be
    re-inserted forever. The hidden-sheet path already uses whole seconds.

    Args:
        revision_time: ISO format "YYYY-MM-DDTHH:MM:SS.fffZ"

    Returns:
        Unix timestamp as int (whole seconds)
    """
    dt = datetime.datetime.strptime(revision_time, "%Y-%m-%dT%H:%M:%S.%fZ")
    return int(dt.timestamp())


# ── Activity Recording ──────────────────────────────────────────────────


def _record_solver_activity(
    puzzle_id: int, solver_id: int, threadname: str, edit_ts: float = None
) -> bool:
    """
    Record solver activity on a puzzle via direct database insert.

    Args:
        puzzle_id: Puzzle database ID
        solver_id: Solver database ID
        threadname: Name of worker thread (for logging)
        edit_ts: Optional Unix timestamp of the actual edit. When provided,
            the activity row's time column is set to this value (not NOW()).
            This ensures the "last sheet activity" timestamp matches the
            real edit time, so duplicate detection works correctly.

    Returns:
        True on success, False on failure
    """
    try:
        conn = _get_db_connection()
        log_activity(
            puzzle_id, "revise", solver_id, "bigjimmybot", conn, timestamp=edit_ts
        )
        debug_log(
            4,
            f"[Thread: {threadname}] Recorded activity for puzzle {puzzle_id}, solver {solver_id}"
            + (f" (edit_ts={edit_ts})" if edit_ts else ""),
        )
        return True
    except Exception as e:
        debug_log(2, f"[Thread: {threadname}] Failed to record activity: {e}")
        return False


def _assign_solver_to_puzzle(puzzle_id: int, solver_id: int, threadname: str) -> bool:
    """
    Assign a solver to a puzzle via direct database update.

    Args:
        puzzle_id: Puzzle database ID
        solver_id: Solver database ID
        threadname: Name of worker thread (for logging)

    Returns:
        True on success, False on failure
    """
    try:
        conn = _get_db_connection()
        assign_solver_to_puzzle(puzzle_id, solver_id, conn, source="bigjimmybot")
        debug_log(
            4,
            f"[Thread: {threadname}] Assigned solver {solver_id} to puzzle {puzzle_id}",
        )
        return True
    except Exception as e:
        debug_log(
            2,
            f"[Thread: {threadname}] Failed to assign solver: {e}",
        )
        return False


# ── Activity Processing ─────────────────────────────────────────────────


def _process_activity_records(
    records: List[Dict[str, Any]],
    puzzle: Dict[str, Any],
    last_sheet_act_ts: float,
    threadname: str,
    use_hidden_sheet: bool,
) -> None:
    """
    Process activity records from either hidden sheet or Revisions API.

    This is the core logic for detecting new edits, recording activity,
    and auto-assigning solvers. Works with both tracking methods.

    Args:
        records: List of editor records (hidden sheet) or revision records (legacy)
        puzzle: Puzzle dictionary from database
        last_sheet_act_ts: Last recorded sheet activity timestamp (Unix)
        threadname: Name of worker thread (for logging)
        use_hidden_sheet: True for hidden sheet format, False for revisions format
    """
    for record in records:
        # Normalize differences between hidden sheet and revisions formats
        if use_hidden_sheet:
            identifier = record["solvername"]
            edit_ts = record["timestamp"]  # Already Unix timestamp
            match_type = "name"
        else:
            identifier = record["lastModifyingUser"]["emailAddress"]
            edit_ts = _parse_revision_timestamp(record["modifiedTime"])
            match_type = "email"

        # Skip bot's own activity
        if use_hidden_sheet and identifier.lower() == "bigjimmy":
            continue

        # Check if this edit is newer than last recorded activity
        if edit_ts <= last_sheet_act_ts:
            continue

        # New activity detected!
        debug_log(
            4,
            f"[Thread: {threadname}] New edit on puzzle {puzzle['name']} by {identifier} "
            f"at {datetime.datetime.fromtimestamp(edit_ts)} "
            f"(last sheet activity was {datetime.datetime.fromtimestamp(last_sheet_act_ts) if last_sheet_act_ts else 'never'})",
        )

        # Look up solver ID
        solver_id = _get_solver_id(identifier, match_type)
        if solver_id == 0:
            debug_log(
                2,
                f"[Thread: {threadname}] solver {identifier} not found in solver db. Skipping.",
            )
            continue

        # Fetch solver info to check current assignment
        try:
            conn = _get_db_connection()
            # lastact here means "last worked on something": sheet edits,
            # assignments, interactions. A status change or note the solver
            # made on some puzzle (attributed to them since the activity
            # attribution change) must not make a sheet edit look stale.
            solver_info = get_solver_by_id_from_db(
                solver_id, conn, lastact_types=SOLVER_WORK_ACTIVITY_TYPES
            )
        except Exception as e:
            debug_log(
                2,
                f"[Thread: {threadname}] Error fetching solver {solver_id}: {e}",
            )
            continue

        if not solver_info:
            debug_log(
                2,
                f"[Thread: {threadname}] Solver {solver_id} not found in database",
            )
            continue

        # Check if edit is newer than solver's last activity (BEFORE recording
        # new activity, so the comparison uses the solver's pre-existing lastact)
        if not solver_info["lastact"]:
            last_solver_act_ts = 0
        else:
            # MySQL returns datetime objects directly; convert to Unix timestamp
            last_solver_act_ts = solver_info["lastact"]["time"].timestamp()

        # Only auto-assign if solver is not already on this puzzle
        if solver_info["puzz"] == puzzle["name"]:
            debug_log(
                4,
                f"[Thread: {threadname}] Solver {solver_info['name']} already assigned to {puzzle['name']}, skipping auto-assign",
            )
        else:
            debug_log(
                4,
                f"[Thread: {threadname}] Puzzle {puzzle['name']}: Edit at {datetime.datetime.fromtimestamp(edit_ts)}, "
                f"solver {solver_info['name']} last activity at {datetime.datetime.fromtimestamp(last_solver_act_ts) if last_solver_act_ts else 'never'}",
            )

            # Auto-assign if enabled and edit is newer than solver's last activity
            if configstruct["BIGJIMMY_AUTOASSIGN"] != "true":
                debug_log(
                    4,
                    f"[Thread: {threadname}] Puzzle {puzzle['name']}: Auto-assign disabled (BIGJIMMY_AUTOASSIGN={configstruct.get('BIGJIMMY_AUTOASSIGN', 'not set')})",
                )
            elif edit_ts <= last_solver_act_ts:
                debug_log(
                    4,
                    f"[Thread: {threadname}] Puzzle {puzzle['name']}: Edit timestamp {edit_ts} <= solver's last activity {last_solver_act_ts}, not auto-assigning",
                )
            else:
                debug_log(
                    4,
                    f"[Thread: {threadname}] Auto-assigning solver {solver_id} ({solver_info['name']}) to puzzle {puzzle['id']} ({puzzle['name']})",
                )
                _assign_solver_to_puzzle(puzzle["id"], solver_id, threadname)

        # Always record activity (after assignment decision, so lastact comparison
        # above uses the solver's pre-existing activity, not the one we're about to create).
        # Pass edit_ts so the activity row's time matches the actual sheet edit,
        # not the server's current time — this is critical for duplicate detection.
        _record_solver_activity(puzzle["id"], solver_id, threadname, edit_ts=edit_ts)


# ── Sheet Info & Metadata ───────────────────────────────────────────────


def _fetch_sheet_info(
    puzzle: Dict[str, Any], threadname: str
) -> tuple[Dict[str, Any], int]:
    """
    Fetch sheet information using appropriate method (hidden sheet or legacy).

    Attempts to activate add-on if not yet enabled.

    Args:
        puzzle: Puzzle dictionary from database
        threadname: Name of worker thread (for logging)

    Returns:
        Tuple of (sheet_info dict, sheetenabled flag)
    """
    global _last_activity_read_ok
    sheetenabled = puzzle.get("sheetenabled", 0)

    if sheetenabled == 1:
        drive_id = puzzle["drive_id"]

        # Fast-skip for puzzles in their failure cooldown. It expires, so a
        # sheet that recovers is picked up again without a bot restart.
        if time.monotonic() < _sheet_skip_until.get(drive_id, 0):
            debug_log(
                4,
                f"[Thread: {threadname}] Skipping {puzzle['name']} — "
                f"in failure cooldown ({_sheet_failure_counts.get(drive_id, 0)} failures)",
            )
            return {"editors": [], "sheetcount": None, "error": True}, 1

        # Sheet has add-on enabled, use the hidden sheet approach
        debug_log(
            4,
            f"[Thread: {threadname}] Using hidden sheet tracking for {puzzle['name']} (sheetenabled=1)",
        )
        sheet_info = get_puzzle_sheet_info_activity(puzzle["drive_id"], puzzle["name"])

        if sheet_info.get("error"):
            google_healthy = (
                _last_activity_read_ok is not None
                and time.monotonic() - _last_activity_read_ok
                < _GOOGLE_HEALTHY_WINDOW_SECONDS
            )
            if sheet_info.get("error_transient") and not google_healthy:
                # Nothing has read successfully lately: Google (or our
                # network) is down, not this sheet. Don't count it.
                debug_log(
                    3,
                    f"[Thread: {threadname}] Transient _pb_activity error for {puzzle['name']} "
                    f"with no recent successful reads; not counting toward repair",
                )
                return sheet_info, 1

            _sheet_failure_counts[drive_id] = _sheet_failure_counts.get(drive_id, 0) + 1
            fail_count = _sheet_failure_counts[drive_id]

            debug_log(
                2,
                f"[Thread: {threadname}] _pb_activity error for {puzzle['name']} "
                f"(consecutive failure #{fail_count})",
            )

            if fail_count == _REPAIR_AFTER_FAILURES:
                debug_log(
                    2,
                    f"[Thread: {threadname}] Attempting _pb_activity repair for {puzzle['name']}",
                )
                try:
                    repaired = repair_activity_sheet(puzzle["drive_id"], puzzle["name"])
                    if repaired:
                        debug_log(
                            2,
                            f"[Thread: {threadname}] Repair succeeded for {puzzle['name']}, "
                            f"resetting failure count",
                        )
                        _sheet_failure_counts[drive_id] = 0
                        # Don't re-read this cycle — let next loop pick up the fresh sheet
                    else:
                        debug_log(
                            1,
                            f"[Thread: {threadname}] Repair failed for {puzzle['name']}",
                        )
                except Exception as e:
                    debug_log(
                        1,
                        f"[Thread: {threadname}] Repair exception for {puzzle['name']}: {e}",
                    )

            if fail_count >= _SKIP_AFTER_FAILURES:
                _sheet_skip_until[drive_id] = time.monotonic() + _SKIP_COOLDOWN_SECONDS
                debug_log(
                    1,
                    f"[Thread: {threadname}] Skipping {puzzle['name']} for "
                    f"{_SKIP_COOLDOWN_SECONDS // 60} min — "
                    f"{fail_count} consecutive _pb_activity failures (repair did not help)",
                )

            # Return the error result as-is — caller processes empty editors harmlessly
            return sheet_info, 1
        else:
            # Success — reset failure counter
            _last_activity_read_ok = time.monotonic()
            _sheet_failure_counts.pop(drive_id, None)
            _sheet_skip_until.pop(drive_id, None)
            return sheet_info, 1

    # sheetenabled=0: Add-on may already be deployed (pbrest sets it during creation)
    # but the DB flag wasn't set. Try reading _pb_activity first — if it works,
    # promote to sheetenabled=1. Otherwise fall back to legacy Revisions API.
    debug_log(
        4,
        f"[Thread: {threadname}] Probing hidden sheet for {puzzle['name']} (sheetenabled=0)",
    )

    sheet_info = get_puzzle_sheet_info_activity(puzzle["drive_id"], puzzle["name"])

    if not sheet_info.get("error") and (
        sheet_info.get("editors") or sheet_info.get("sheetcount") is not None
    ):
        # Hidden sheet exists and returned data — promote to sheetenabled=1
        debug_log(
            3,
            f"[Thread: {threadname}] Hidden sheet found for {puzzle['name']}, promoting sheetenabled=1",
        )
        try:
            conn = _get_db_connection()
            update_puzzle_field(puzzle["id"], "sheetenabled", 1, conn)
        except Exception as e:
            debug_log(
                2,
                f"[Thread: {threadname}] Failed to update sheetenabled in DB: {e}",
            )
        return sheet_info, 1

    # Hidden sheet not available (no data and no error = sheet doesn't exist yet,
    # or error reading it). Fall back to legacy Revisions API.
    debug_log(
        4,
        f"[Thread: {threadname}] No hidden sheet data for {puzzle['name']}, using legacy Revisions API",
    )
    sheet_info = get_puzzle_sheet_info_legacy(puzzle["drive_id"], puzzle["name"])
    return sheet_info, 0


def _update_sheet_count(
    puzzle: Dict[str, Any], sheet_info: Dict[str, Any], threadname: str
) -> None:
    """
    Update puzzle sheet count if changed.

    Args:
        puzzle: Puzzle dictionary from database
        sheet_info: Sheet info from Google API
        threadname: Name of worker thread (for logging)
    """
    if sheet_info["sheetcount"] is not None and sheet_info["sheetcount"] != puzzle.get(
        "sheetcount"
    ):
        debug_log(
            4,
            f"[Thread: {threadname}] Updating sheetcount for {puzzle['name']}: "
            f"{puzzle.get('sheetcount')} -> {sheet_info['sheetcount']}",
        )
        try:
            conn = _get_db_connection()
            update_puzzle_field(
                puzzle["id"], "sheetcount", sheet_info["sheetcount"], conn
            )
        except Exception as e:
            debug_log(
                1,
                f"[Thread: {threadname}] Failed to update sheetcount: {e}",
            )


def _fetch_last_sheet_activity(
    puzzle: Dict[str, Any], threadname: str
) -> Optional[Dict[str, Any]]:
    """
    Fetch last sheet activity timestamp for puzzle via direct database query.

    Args:
        puzzle: Puzzle dictionary from database
        threadname: Name of worker thread (for logging)

    Returns:
        Activity dict from database, or None if no activity or fetch failed.
        The 'time' field is a datetime object when present.
    """
    try:
        conn = _get_db_connection()
        lastsheetact = get_last_sheet_activity_for_puzzle(puzzle["id"], conn)
        debug_log(
            5,
            f"[Thread: {threadname}] Fetched lastsheetact for {puzzle['name']}: {lastsheetact}",
        )
        return lastsheetact
    except Exception as e:
        debug_log(
            1,
            f"[Thread: {threadname}] Error fetching lastsheetact for {puzzle['name']}: {e}",
        )
        return None


def _process_sheet_activity(
    puzzle: Dict[str, Any],
    sheet_info: Dict[str, Any],
    sheetenabled: int,
    threadname: str,
) -> None:
    """
    Process sheet activity and update solver assignments.

    Args:
        puzzle: Puzzle dictionary from database
        sheet_info: Sheet info from Google API
        sheetenabled: 1 for hidden sheet, 0 for legacy
        threadname: Name of worker thread (for logging)
    """
    # Fetch last sheet activity for this puzzle
    last_sheet_act = _fetch_last_sheet_activity(puzzle, threadname)

    # Note: last_sheet_act can be None for puzzles with no previous sheet activity
    # This is normal and should be treated as timestamp=0, not as an error

    # Convert to Unix timestamp for comparison
    last_sheet_act_ts = 0
    if last_sheet_act and last_sheet_act.get("time"):
        # MySQL returns datetime objects directly; convert to Unix timestamp
        last_sheet_act_ts = last_sheet_act["time"].timestamp()

    debug_log(
        5,
        f"[Thread: {threadname}] {puzzle['name']}: last_sheet_act_ts = {last_sheet_act_ts}",
    )

    # Process activity records using unified function
    if sheetenabled == 1:
        # Hidden sheet approach
        records = sheet_info.get("editors", [])
        debug_log(
            4,
            f"[Thread: {threadname}] Processing {len(records)} editor records from hidden sheet for {puzzle['name']}",
        )
        _process_activity_records(records, puzzle, last_sheet_act_ts, threadname, True)
    else:
        # Legacy Revisions API approach
        records = sheet_info.get("revisions", [])
        debug_log(
            4,
            f"[Thread: {threadname}] Processing {len(records)} revision records from Revisions API for {puzzle['name']}",
        )
        _process_activity_records(records, puzzle, last_sheet_act_ts, threadname, False)


# ── Abandoned Puzzle Detection ──────────────────────────────────────────


def _check_abandoned_puzzle(puzzle: Dict[str, Any], threadname: str) -> None:
    """
    Check if puzzle is abandoned and mark it accordingly.

    A puzzle is abandoned if it's "Being worked" with no solvers and no recent activity.

    Args:
        puzzle: Puzzle dictionary from database
        threadname: Name of worker thread (for logging)
    """
    if puzzle.get("status") != "Being worked":
        return

    cur_solvers = puzzle.get("cursolvers")
    if cur_solvers and cur_solvers.strip():
        return  # Has solvers, not abandoned

    # No current solvers, check if activity is stale
    abandoned_timeout_minutes = int(
        configstruct.get("BIGJIMMY_ABANDONED_TIMEOUT_MINUTES", 10)
    )
    abandoned_timeout_seconds = abandoned_timeout_minutes * 60
    abandoned_status = configstruct.get("BIGJIMMY_ABANDONED_STATUS", "Abandoned")

    # Fetch lastact (any activity type - superset of lastsheetact)
    try:
        conn = _get_db_connection()
        lastact = get_last_activity_for_puzzle(puzzle["id"], conn)
    except Exception as e:
        debug_log(
            2,
            f"[Thread: {threadname}] Error fetching lastact for {puzzle['name']}: {e}",
        )
        return

    if not lastact or not lastact.get("time"):
        # No activity recorded, wait for next cycle
        debug_log(
            4,
            f"[Thread: {threadname}] Puzzle {puzzle['name']} has no activity yet, will check again next cycle",
        )
        return

    try:
        # MySQL returns datetime objects directly
        lastact_time = lastact["time"]
        now = datetime.datetime.utcnow()
        time_since_activity = (now - lastact_time).total_seconds()

        if time_since_activity > abandoned_timeout_seconds:
            debug_log(
                3,
                f"[Thread: {threadname}] Puzzle {puzzle['name']} inactive for {time_since_activity / 60:.1f} min "
                f"(threshold: {abandoned_timeout_minutes}), no solvers",
            )

            try:
                conn = _get_db_connection()
                update_puzzle_field(
                    puzzle["id"], "status", abandoned_status, conn, source="bigjimmybot"
                )
                debug_log(
                    3,
                    f"[Thread: {threadname}] Set puzzle {puzzle['name']} status to '{abandoned_status}'",
                )
            except Exception as e:
                debug_log(
                    1,
                    f"[Thread: {threadname}] Failed to update status for {puzzle['name']}: {e}",
                )
    except Exception as e:
        debug_log(
            2,
            f"[Thread: {threadname}] Error processing lastact time for {puzzle['name']}: {e}",
        )


# ── Puzzle Processing ──────────────────────────────────────────────────


def _process_puzzle(puzzle: Dict[str, Any], threadname: str) -> None:
    """
    Process a single puzzle: fetch sheet info, track activity, check abandoned status.

    Args:
        puzzle: Puzzle dictionary from database
        threadname: Name of worker thread (for logging)
    """
    puzzle_start_time = time.time()
    debug_log(4, f"[Thread: {threadname}] Fetched from queue puzzle: {puzzle['name']}")

    # Fetch sheet information (tries to activate add-on if needed)
    sheet_info, sheetenabled = _fetch_sheet_info(puzzle, threadname)

    # Update sheet count if changed
    _update_sheet_count(puzzle, sheet_info, threadname)

    # Process sheet activity and update solver assignments
    _process_sheet_activity(puzzle, sheet_info, sheetenabled, threadname)

    # Check for abandoned puzzles
    _check_abandoned_puzzle(puzzle, threadname)

    # Log per-puzzle timing
    puzzle_elapsed = time.time() - puzzle_start_time
    debug_log(
        4,
        f"[Thread: {threadname}] Finished processing puzzle {puzzle['name']} in {puzzle_elapsed:.2f} seconds",
    )


# ── Worker Thread ──────────────────────────────────────────────────────


def _check_puzzle_from_queue(threadname: str, q: queue.Queue) -> int:
    """
    Worker thread main loop: process puzzles from queue.

    Args:
        threadname: Name of this worker thread (for logging)
        q: Queue containing puzzle dictionaries

    Returns:
        0 on normal exit
    """
    global EXIT_FLAG

    while not EXIT_FLAG:
        # Blocking get with timeout: no busy-wait on an empty queue, and the
        # timeout lets the thread notice EXIT_FLAG.
        try:
            puzzle = q.get(timeout=1)
        except queue.Empty:
            continue

        # Rate limiting is now handled by _rate_limiter.acquire() in pbgooglelib

        try:
            _process_puzzle(puzzle, threadname)
        except Exception as e:
            debug_log(
                1,
                f"[Thread: {threadname}] Error processing puzzle {puzzle.get('name', 'unknown')}: {e}",
            )
        finally:
            q.task_done()

    debug_log(4, f"Exiting puzzthread {threadname}")
    return 0


class PuzzleThread(threading.Thread):
    """Worker thread for processing puzzles from the queue."""

    def __init__(self, thread_id: int, name: str, q: queue.Queue):
        """
        Initialize puzzle worker thread.

        Args:
            thread_id: Unique thread ID
            name: Thread name (for logging)
            q: Queue to process puzzles from
        """
        threading.Thread.__init__(self)
        self.thread_id = thread_id
        self.name = name
        self.q = q

    def run(self):
        """Thread main loop."""
        _check_puzzle_from_queue(self.name, self.q)


# ── Self-healing tracker activation ─────────────────────────────────────


def _needs_activation(puzzle: Dict[str, Any]) -> bool:
    """An unsolved puzzle with a real sheet that has no tracker yet."""
    drive_id = puzzle.get("drive_id") or ""
    return (
        puzzle.get("status") != "Solved"
        and not puzzle.get("sheetenabled")
        and bool(drive_id)
        and drive_id != "xxxskippedbyconfigxxx"
    )


def _select_activation_candidates(
    puzzles: List[Dict[str, Any]], now: float, limit: int
) -> List[Dict[str, Any]]:
    """Pick at most `limit` puzzles to retry activation on this pass.

    Nothing while the global (post-429) backoff runs; skips puzzles in their
    own backoff; newest puzzles first, since those are the ones being worked.
    """
    if limit <= 0 or now < _activation_backoff_until:
        return []
    eligible = [
        p
        for p in puzzles
        if _needs_activation(p)
        and now >= _activation_puzzle_retry_after.get(int(p["id"]), 0.0)
    ]
    eligible.sort(key=lambda p: int(p["id"]), reverse=True)
    return eligible[:limit]


def _note_activation_rate_limited(now: float) -> None:
    """Start or double the global backoff after a 429."""
    global _activation_backoff_until, _activation_backoff_seconds
    if _activation_backoff_seconds <= 0:
        _activation_backoff_seconds = _ACTIVATION_RATE_LIMIT_BACKOFF_BASE
    else:
        _activation_backoff_seconds = min(
            _activation_backoff_seconds * 2, _ACTIVATION_RATE_LIMIT_BACKOFF_MAX
        )
    _activation_backoff_until = now + _activation_backoff_seconds


def _note_activation_succeeded() -> None:
    """A success means the quota is open again: drop the global backoff."""
    global _activation_backoff_until, _activation_backoff_seconds
    _activation_backoff_seconds = 0.0
    _activation_backoff_until = 0.0


def _note_activation_failed(puzzle_id: int, now: float) -> float:
    """Back off one puzzle after a non-quota failure. Returns the delay."""
    failures = _activation_puzzle_failures.get(puzzle_id, 0) + 1
    _activation_puzzle_failures[puzzle_id] = failures
    delay = min(
        _ACTIVATION_PUZZLE_BACKOFF_BASE * (2 ** (failures - 1)),
        _ACTIVATION_PUZZLE_BACKOFF_MAX,
    )
    _activation_puzzle_retry_after[puzzle_id] = now + delay
    return delay


def _still_unactivated(puzzle_id: int, conn) -> bool:
    """Re-read sheetenabled: a worker may have promoted the puzzle this pass
    (its hidden sheet turned out to be live), and a second script on the
    same sheet would only duplicate the tracker."""
    cursor = conn.cursor()
    cursor.execute("SELECT sheetenabled FROM puzzle WHERE id = %s", (puzzle_id,))
    row = cursor.fetchone()
    if row is None:
        return False
    value = row["sheetenabled"] if isinstance(row, dict) else row[0]
    return not value


def _retry_sheet_activations(
    puzzles: List[Dict[str, Any]], now: Optional[float] = None
) -> Dict[str, int]:
    """Retry Apps Script activation for unsolved puzzles with sheetenabled=0.

    At most BIGJIMMY_ACTIVATION_RETRIES_PER_PASS (default 2, 0 disables) per
    pass, one attempt each (no in-call retry sleeps, so the loop is never held
    up). The first 429 ends the pass and pauses all retries for 5 minutes,
    doubling on each further 429 up to an hour; a success clears that. Any
    other failure backs off that one puzzle, 10 minutes doubling up to 6
    hours. On success the puzzle gets sheetenabled=1.

    Returns counts {"attempted", "activated", "rate_limited", "failed"}.
    """
    summary = {"attempted": 0, "activated": 0, "rate_limited": 0, "failed": 0}
    if now is None:
        now = time.monotonic()
    try:
        limit = int(
            configstruct.get(
                "BIGJIMMY_ACTIVATION_RETRIES_PER_PASS",
                _ACTIVATION_RETRIES_PER_PASS_DEFAULT,
            )
        )
    except (TypeError, ValueError):
        limit = _ACTIVATION_RETRIES_PER_PASS_DEFAULT

    candidates = _select_activation_candidates(puzzles, now, limit)
    if not candidates:
        return summary

    conn = _get_db_connection()
    for puzzle in candidates:
        puzzle_id = int(puzzle["id"])
        try:
            if not _still_unactivated(puzzle_id, conn):
                continue
        except Exception as e:
            debug_log(
                2,
                f"Activation retry: could not re-read sheetenabled for {puzzle['name']}: {e}",
            )
            continue

        summary["attempted"] += 1
        result = try_activate_puzzle_sheet(
            puzzle["drive_id"], puzzle["name"], max_retries=1
        )
        record_sheet_activation_stats(result, conn)

        if result["status"] == ACTIVATION_ACTIVATED:
            summary["activated"] += 1
            _note_activation_succeeded()
            _activation_puzzle_failures.pop(puzzle_id, None)
            _activation_puzzle_retry_after.pop(puzzle_id, None)
            try:
                update_puzzle_field(puzzle_id, "sheetenabled", 1, conn)
                debug_log(
                    3,
                    f"Activation retry: sheet tracking now enabled for {puzzle['name']}",
                )
            except Exception as e:
                debug_log(
                    2,
                    f"Activation retry: activated {puzzle['name']} but could not set sheetenabled: {e}",
                )
        elif result["status"] == ACTIVATION_RATE_LIMITED:
            summary["rate_limited"] += 1
            _note_activation_rate_limited(now)
            debug_log(
                2,
                f"Activation retry for {puzzle['name']} rate-limited by Google; pausing activation retries "
                f"for {int(_activation_backoff_seconds)}s: {result['error']}",
            )
            break
        else:
            summary["failed"] += 1
            delay = _note_activation_failed(puzzle_id, now)
            debug_log(
                2,
                f"Activation retry for {puzzle['name']} failed ({result['status']}); "
                f"next try in {int(delay)}s: {result['error']}",
            )
    return summary


# ── Metrics & Stats ─────────────────────────────────────────────────────


def _post_botstats_metrics(
    loop_elapsed: float,
    setup_elapsed: float,
    processing_elapsed: float,
    puzzle_count: int,
) -> None:
    """
    Post timing statistics to database for Prometheus metrics.

    Args:
        loop_elapsed: Total loop time in seconds
        setup_elapsed: Setup phase time in seconds
        processing_elapsed: Processing phase time in seconds
        puzzle_count: Number of puzzles processed
    """
    try:
        conn = _get_db_connection()
        update_botstat("bigjimmy_loop_time_seconds", f"{loop_elapsed:.2f}", conn)
        update_botstat("bigjimmy_loop_setup_seconds", f"{setup_elapsed:.2f}", conn)
        update_botstat(
            "bigjimmy_loop_processing_seconds", f"{processing_elapsed:.2f}", conn
        )
        update_botstat("bigjimmy_loop_puzzle_count", str(puzzle_count), conn)
        if puzzle_count > 0:
            update_botstat(
                "bigjimmy_avg_seconds_per_puzzle",
                f"{processing_elapsed / puzzle_count:.2f}",
                conn,
            )
        quota_failures = get_quota_failure_count()
        update_botstat("bigjimmy_quota_failures", str(quota_failures), conn)
    except Exception as e:
        debug_log(2, f"Failed to post botstats metrics: {e}")


# ── Main Bot Loop ───────────────────────────────────────────────────────


def main():
    """Main bot loop: fetch puzzles, spawn workers, wait for completion."""
    global EXIT_FLAG, THREAD_COUNTER, THREADS, LOOP_ITERATIONS_TOTAL

    # Initialize Google Drive API
    if initdrive() != 0:
        debug_log(0, "google drive init failed. Fatal.")
        sys.exit(255)

    debug_log(3, f"google drive init succeeded. Hunt folder id: {pblib.huntfolderid}")

    # Write health file immediately after init — signals to ECS that the
    # container is alive before the first (potentially slow) iteration runs.
    # Without this, a cold-start iteration can exceed the health check timeout
    # and cause ECS to kill/restart the task repeatedly.
    try:
        with open("/tmp/bigjimmy-health", "w") as f:
            f.write(str(int(time.time())))
        debug_log(4, "Wrote initial health check file")
    except Exception:
        pass

    while True:
        # Reload config from database each loop
        try:
            refresh_config()
            debug_log(5, "Config reloaded from database")
        except Exception as e:
            debug_log(1, f"Error refreshing config: {e}")

        # Increment and post loop iteration counter
        LOOP_ITERATIONS_TOTAL += 1
        try:
            conn = _get_db_connection()
            update_botstat(
                "bigjimmy_loop_iterations_total", str(LOOP_ITERATIONS_TOTAL), conn
            )
        except Exception as e:
            debug_log(2, f"Failed to post loop iteration counter: {e}")

        # Skip if Google API is disabled
        if configstruct.get("SKIP_GOOGLE_API", "false") == "true":
            debug_log(3, "SKIP_GOOGLE_API is true, sleeping 5 seconds")
            time.sleep(5)
            # Write health check timestamp — bot is alive, just idle
            try:
                with open("/tmp/bigjimmy-health", "w") as f:
                    f.write(str(int(time.time())))
            except Exception:
                pass
            continue

        # Start timing setup phase
        setup_start_time = time.time()

        # Fetch all puzzles directly from database
        try:
            conn = _get_db_connection()
            rounds = get_all_rounds_with_puzzles(conn)
        except Exception as e:
            debug_log(1, f"Error fetching puzzle data from database: {e}")
            time.sleep(5)  # Brief backoff before retrying on DB error
            continue

        debug_log(4, "loaded round list")

        # Build list of unsolved puzzles
        puzzles = []
        for rnd in rounds:
            puzzles_in_round = rnd["puzzles"]
            debug_log(
                4, f"appending puzzles from round {rnd['id']}: {puzzles_in_round}"
            )
            for puzzle in puzzles_in_round:
                if puzzle["status"] != "Solved":
                    puzzles.append(puzzle)
                else:
                    debug_log(4, f"skipping solved puzzle {puzzle['name']}")
        debug_log(4, "full puzzle structure loaded")

        # Spawn worker threads
        thread_count = int(configstruct["BIGJIMMY_THREADCOUNT"])
        for i in range(1, thread_count + 1):
            thread = PuzzleThread(THREAD_COUNTER, i, WORK_QUEUE)
            thread.start()
            THREADS.append(thread)
            THREAD_COUNTER += 1

        # Put all puzzles in the queue. No lock: workers are already draining,
        # so a bounded put() that blocks (>maxsize puzzles) resolves itself.
        for puzzle in puzzles:
            WORK_QUEUE.put(puzzle)

        # Setup complete, start timing processing phase
        setup_elapsed = time.time() - setup_start_time
        processing_start_time = time.time()
        debug_log(
            4,
            f"Beginning iteration of bigjimmy bot across all puzzles (setup took {setup_elapsed:.2f} sec)",
        )

        # Wait for all tasks to complete
        WORK_QUEUE.join()

        # Signal threads to exit and wait for them
        EXIT_FLAG = 1
        for t in THREADS:
            t.join()

        processing_elapsed = time.time() - processing_start_time
        loop_elapsed = setup_elapsed + processing_elapsed
        debug_log(4, "Completed iteration of bigjimmy bot across all puzzles")
        debug_log(
            3,
            f"Full iteration completed: {len(puzzles)} puzzles in {loop_elapsed:.2f} sec "
            f"(setup: {setup_elapsed:.2f} sec, processing: {processing_elapsed:.2f} sec, "
            f"{processing_elapsed / len(puzzles) if puzzles else 0:.2f} sec/puzzle avg)",
        )

        # Retry tracker activation on sheets that never got it (bounded,
        # with backoff; never fatal to the loop).
        try:
            retried = _retry_sheet_activations(puzzles)
            if retried["attempted"]:
                debug_log(3, f"Activation retries this pass: {retried}")
        except Exception as e:
            debug_log(1, f"Activation retry pass failed: {e}")

        # Post timing stats to database for Prometheus metrics
        _post_botstats_metrics(
            loop_elapsed, setup_elapsed, processing_elapsed, len(puzzles)
        )

        # Write health check timestamp (used by ECS container health check)
        try:
            with open("/tmp/bigjimmy-health", "w") as f:
                f.write(str(int(time.time())))
        except Exception:
            pass  # Non-fatal — don't crash the bot over a health file

        # Reset for next iteration
        EXIT_FLAG = 0
        THREADS = []

        # Force garbage collection and log memory usage for leak detection
        gc.collect()
        rss_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        # macOS reports bytes, Linux reports KB
        rss_mb = rss_kb / 1024 if sys.platform == "linux" else rss_kb / (1024 * 1024)
        debug_log(
            3,
            f"Memory: RSS={rss_mb:.1f} MB after gc.collect() (iteration {LOOP_ITERATIONS_TOTAL})",
        )


if __name__ == "__main__":
    main()
