"""Google Drive/Sheets integration — sheet creation, activity tracking, and user management."""

import os.path
import sys
import time
import random
import threading
from typing import Optional
import googleapiclient
from googleapiclient.discovery import build
from google.auth.transport.requests import Request
from google.oauth2 import service_account
import google_auth_httplib2
import httplib2
import pblib
import json
from pblib import debug_log, configstruct


service = None
sheetsservice = None
creds = None
admincreds = None

# Thread-local storage for reusable AuthorizedHttp clients.
# Each bigjimmy worker thread gets ONE http client that's reused across
# all Google API calls in that thread, instead of creating a new one per call.
_thread_local = threading.local()

# Socket timeout for the per-thread client. httplib2.Http() defaults to
# none, so one hung Google call would stall its bigjimmy thread forever.
# Matches googleapiclient's own default for clients that build() creates.
GOOGLE_HTTP_TIMEOUT_SEC = 60


def _get_thread_http():
    """Return a reusable AuthorizedHttp for the current thread.

    Creates one on first call per thread; reuses it thereafter.
    This avoids the memory leak of creating a new httplib2.Http() +
    AuthorizedHttp wrapper on every API call (60-80 per iteration).
    """
    http = getattr(_thread_local, "authorized_http", None)
    if http is None and creds is not None:
        http = google_auth_httplib2.AuthorizedHttp(creds, http=httplib2.Http(timeout=GOOGLE_HTTP_TIMEOUT_SEC))
        _thread_local.authorized_http = http
    return http


# Cached Apps Script API service client (created on first use).
# build() downloads and parses the discovery document (~50-100 KB),
# so we only want to do it once.
_script_service = None
_script_service_lock = threading.Lock()

# Thread-safe counter for quota failures (read by bigjimmybot for metrics)
quota_failure_count = 0
quota_failure_lock = threading.Lock()

# Default retry/delay constants (can be overridden via config)
_DEFAULT_MAX_RETRIES = 10
_DEFAULT_RETRY_DELAY_SECONDS = 5

# Default queries-per-minute limit (Google Sheets API hard limit is 60)
_DEFAULT_QPM = 55


class _GoogleApiRateLimiter:
    """Global rate limiter for Google API calls using slot reservation.

    Ensures API calls are spaced at minimum intervals to stay within
    the Google Sheets API's per-minute quota. Thread-safe.

    Threads call acquire() before making any Google API request.
    Each call reserves the next available time slot and sleeps until
    that slot arrives. QPM is read from config on each call so it
    can be tuned at runtime via the admin UI.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._next_slot = 0.0

    def acquire(self):
        """Block until the next API call slot is available."""
        qpm = int(configstruct.get("BIGJIMMY_GOOGLE_API_QPM", _DEFAULT_QPM))
        min_interval = 60.0 / max(qpm, 1)

        with self._lock:
            now = time.time()
            if self._next_slot <= now:
                # Slot is in the past — go immediately, reserve next
                self._next_slot = now + min_interval
                wait_time = 0.0
            else:
                # Must wait for the next slot
                wait_time = self._next_slot - now
                self._next_slot += min_interval

        if wait_time > 0:
            time.sleep(wait_time)


_rate_limiter = _GoogleApiRateLimiter()


def _increment_quota_failure():
    """Thread-safe increment of quota failure counter."""
    global quota_failure_count
    with quota_failure_lock:
        quota_failure_count += 1


def get_quota_failure_count():
    """Get current quota failure count (called by bigjimmybot)."""
    with quota_failure_lock:
        return quota_failure_count


SCOPES = [
    "https://www.googleapis.com/auth/drive.metadata.readonly",
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/drive.appdata",
    "https://www.googleapis.com/auth/drive.file",
]

ADMINSCOPES = ["https://www.googleapis.com/auth/admin.directory.user"]


def _get_service_account_info():
    """Return service account credentials as a dict.

    Prefers SERVICE_ACCOUNT_JSON from the config table (stores the full JSON
    content of the key file).  Falls back to reading SERVICE_ACCOUNT_FILE from
    disk so that existing deployments continue to work without changes.
    """
    sa_json = configstruct.get("SERVICE_ACCOUNT_JSON", "")
    if sa_json:
        try:
            return json.loads(sa_json)
        except json.JSONDecodeError as e:
            debug_log(0, f"SERVICE_ACCOUNT_JSON is invalid JSON: {e}")
            raise Exception(f"SERVICE_ACCOUNT_JSON in config table is not valid JSON: {e}")

    # Fall back to file-based credential
    sa_file = configstruct.get("SERVICE_ACCOUNT_FILE", "service-account.json")
    if not os.path.exists(sa_file):
        debug_log(0, f"Service account not configured: no SERVICE_ACCOUNT_JSON and file not found: {sa_file}")
        raise Exception(
            "Google service account not configured. Set SERVICE_ACCOUNT_JSON in the config table "
            "with the full contents of your service account key file, or place the key file at "
            f"the path in SERVICE_ACCOUNT_FILE (currently: {sa_file})."
        )
    with open(sa_file) as f:
        return json.load(f)


def _get_impersonation_subject():
    """Get the domain user email to impersonate for API calls."""
    subject = configstruct.get("SERVICE_ACCOUNT_SUBJECT", "")
    if not subject:
        debug_log(0, "SERVICE_ACCOUNT_SUBJECT not set in config table")
        raise Exception(
            "SERVICE_ACCOUNT_SUBJECT must be set in the config table to a domain admin email "
            "(e.g. bigjimmy@importanthuntpoll.org) for service account impersonation."
        )
    return subject


def initadmin():
    """Initialize admin credentials via service account with Domain-Wide Delegation."""
    debug_log(4, "start")

    global admincreds
    global ADMINSCOPES

    if admincreds is not None:
        debug_log(5, "Admin credentials already initialized, skipping")
        return

    sa_info = _get_service_account_info()
    subject = _get_impersonation_subject()

    debug_log(4, f"Loading admin credentials from service account (subject: {subject})")
    admincreds = service_account.Credentials.from_service_account_info(
        sa_info, scopes=ADMINSCOPES, subject=subject
    )
    debug_log(3, "Admin credentials initialized via service account")


def initdrive():
    """Initialize Drive and Sheets services; create hunt folder if needed. Returns 0.

    Safe to call multiple times — skips if already initialized.
    Previously re-created credentials and service clients on every call,
    leaking ~100 KB of parsed discovery documents each time.
    """
    debug_log(4, "start")

    if configstruct["SKIP_GOOGLE_API"] == "true":
        debug_log(3, "google docs auth and init skipped by config.")
        return 0

    global service
    global sheetsservice
    global creds
    global SCOPES

    # Skip if already initialized — avoids recreating credentials and
    # build() service clients on every Google API operation.
    if service is not None and sheetsservice is not None and creds is not None:
        debug_log(5, "Drive/Sheets services already initialized, skipping")
        return 0

    sa_info = _get_service_account_info()
    subject = _get_impersonation_subject()

    debug_log(4, f"Loading Drive/Sheets credentials from service account (subject: {subject})")
    creds = service_account.Credentials.from_service_account_info(
        sa_info, scopes=SCOPES, subject=subject
    )

    service = build("drive", "v3", credentials=creds)
    sheetsservice = build("sheets", "v4", credentials=creds)
    debug_log(3, "Drive and Sheets services initialized via service account")

    foldername = configstruct["HUNT_FOLDER_NAME"]

    # Check if hunt folder exists
    _rate_limiter.acquire()
    huntfoldercheck = (
        service.files()
        .list(
            fields="files(name), files(id)", spaces="drive", q=f"name='{foldername}'"
        )
        .execute()
    )
    matchingfolders = huntfoldercheck.get("files", None)
    debug_log(5, f"folder search result= {matchingfolders}")

    # Create initial hunt folder if it doesn't exist
    if not matchingfolders or matchingfolders == []:
        debug_log(3, f"Folder named {foldername} not found. Creating.")

        file_metadata = {
            "name": foldername,
            "mimeType": "application/vnd.google-apps.folder",
        }
        _rate_limiter.acquire()
        folder_file = service.files().create(body=file_metadata, fields="id").execute()

        # Set global variable
        pblib.huntfolderid = folder_file.get("id")
        debug_log(
            3,
            f"New hunt root folder {foldername} created with id {pblib.huntfolderid}",
        )
    elif len(matchingfolders) > 1:
        errmsg = f"Multiple folders found matching name {foldername}! Fix this."
        debug_log(0, errmsg)
        sys.exit(255)
    else:
        debug_log(
            4,
            f"Folder named {foldername} found to already exist with id {matchingfolders[0]['id']}",
        )
        pblib.huntfolderid = matchingfolders[0]["id"]
    return 0


def get_puzzle_sheet_info_activity(myfileid, puzzlename=None):
    """
    Get editor activity from the hidden '_pb_activity' sheet.
    Returns dict with 'editors' (list of {solvername, timestamp}), 'sheetcount'
    (int or None), 'error' (bool) and 'error_transient' (bool): True when the
    failure says nothing about this sheet (5xx, network/timeout, exhausted
    429 retries), so callers must not treat it as a corrupt tab.

    This is the Apps Script API approach: a simple onEdit trigger writes editor
    email, unix timestamp, and sheet count to a pre-created hidden sheet named
    '_pb_activity'. This function reads that data via the Sheets values API.

    Email-to-username conversion: strips the @domain portion from the email
    address to produce the puzzleboss username (e.g. 'alice@example.org' → 'alice').

    THREAD SAFE.
    Includes retry logic for rate limit (429) errors.

    Args:
        myfileid: Google Sheets file ID
        puzzlename: Optional puzzle name for logging
    """
    puzz_label = puzzlename if puzzlename else myfileid
    debug_log(5, f"start _pb_activity read for puzzle {puzz_label} (fileid: {myfileid})")

    max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    result = {"editors": [], "sheetcount": None, "error": False, "error_transient": False}

    if configstruct["SKIP_GOOGLE_API"] == "true":
        debug_log(3, "google API skipped by config.")
        return result

    threadsafe_http = _get_thread_http()

    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            response = (
                sheetsservice.spreadsheets()
                .values()
                .get(
                    spreadsheetId=myfileid,
                    range="_pb_activity!A:C",
                )
                .execute(http=threadsafe_http)
            )

            rows = response.get("values", [])
            debug_log(
                4,
                f"[{puzz_label}] _pb_activity returned {len(rows)} rows (including header)",
            )

            # Skip header row (editor, timestamp, num_sheets)
            for row in rows[1:]:
                if len(row) < 2:
                    continue

                email = str(row[0]).strip()
                try:
                    timestamp = int(row[1])
                except (ValueError, TypeError):
                    debug_log(
                        2,
                        f"[{puzz_label}] Invalid timestamp in _pb_activity row: {row}",
                    )
                    continue

                # Convert email to puzzleboss username (strip @domain)
                solvername = email.split("@")[0] if "@" in email else email

                result["editors"].append({
                    "solvername": solvername,
                    "timestamp": timestamp,
                })

                # Use the most recent num_sheets value as the sheet count
                if len(row) >= 3:
                    try:
                        result["sheetcount"] = int(row[2])
                    except (ValueError, TypeError):
                        pass

                debug_log(
                    4,
                    f"[{puzz_label}] Parsed editor activity: solver={solvername} timestamp={timestamp}",
                )

            debug_log(
                5,
                f"[{puzz_label}] Found {len(result['editors'])} editors with activity, sheetcount={result['sheetcount']}",
            )
            break  # Success, exit retry loop

        except googleapiclient.errors.HttpError as e:
            if e.resp.status == 400 and "Unable to parse range" in str(e):
                # _pb_activity sheet doesn't exist yet (no one has edited)
                debug_log(
                    4,
                    f"[{puzz_label}] _pb_activity sheet not found (no edits yet)",
                )
                break
            elif e.resp.status == 429 or "RATE_LIMIT_EXCEEDED" in str(e):
                _increment_quota_failure()
                debug_log(
                    3,
                    f"[{puzz_label}] Rate limit hit reading _pb_activity, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(1, f"[{puzz_label}] Error reading _pb_activity: {e}")
                result["error"] = True
                result["error_transient"] = e.resp.status >= 500 or e.resp.status == 408
                break
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                _increment_quota_failure()
                debug_log(
                    3,
                    f"[{puzz_label}] Rate limit hit reading _pb_activity, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                # Not an HTTP response at all: network, DNS, TLS or timeout
                debug_log(1, f"[{puzz_label}] Error reading _pb_activity: {e}")
                result["error"] = True
                result["error_transient"] = True
                break  # Non-rate-limit error, don't retry
    else:
        if max_retries > 0:
            debug_log(
                1,
                f"[{puzz_label}] EXHAUSTED all {max_retries} retries reading _pb_activity - giving up",
            )
            result["error"] = True
            result["error_transient"] = True  # quota, not the sheet

    return result


def get_puzzle_sheet_info_legacy(myfileid, puzzlename=None):
    """
    Get revisions and sheet count using the old API approach (Revisions API + Sheets API).
    Returns dict with 'revisions' (list) and 'sheetcount' (int or None).

    This is the fallback method for sheets that don't have the Chrome extension enabled.

    THREAD SAFE.
    Includes retry logic for rate limit (429) errors.

    Args:
        myfileid: Google Sheets file ID
        puzzlename: Optional puzzle name for logging
    """
    puzz_label = puzzlename if puzzlename else myfileid
    debug_log(5, f"start (legacy) for puzzle {puzz_label} (fileid: {myfileid})")

    max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    result = {"revisions": [], "sheetcount": None, "error": False}

    if configstruct["SKIP_GOOGLE_API"] == "true":
        debug_log(3, "google API skipped by config.")
        return result

    threadsafe_http = _get_thread_http()

    # Get revisions from Drive API (with retry on rate limit)
    # Only fetch the fields the caller actually uses (emailAddress, me, modifiedTime).
    # fields="*" previously fetched ~20 fields per revision including exportLinks,
    # md5Checksum, size, etc. — wasting ~400-800 bytes/revision × hundreds of revisions.
    revisions_fields = "revisions(lastModifyingUser(emailAddress,me),modifiedTime)"
    revisions_success = False
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            retval = (
                service.revisions()
                .list(fileId=myfileid, fields=revisions_fields)
                .execute(http=threadsafe_http)
            )
            if isinstance(retval, str):
                debug_log(
                    1,
                    f"[{puzz_label}] Revisions API returned string (error): {retval}",
                )
            else:
                all_revisions = retval.get("revisions", [])
                debug_log(
                    5,
                    f"[{puzz_label}] Revisions API returned {len(all_revisions)} total revisions",
                )
                for revision in all_revisions:
                    last_user = revision.get("lastModifyingUser", {})
                    is_me = last_user.get("me", False)
                    if not is_me:
                        result["revisions"].append(revision)
                debug_log(
                    5,
                    f"[{puzz_label}] After filtering, {len(result['revisions'])} revisions",
                )
            revisions_success = True
            break  # Success, exit retry loop
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                _increment_quota_failure()
                debug_log(
                    3,
                    f"[{puzz_label}] Rate limit hit fetching revisions, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(1, f"[{puzz_label}] Error fetching revisions: {e}")
                result["error"] = True
                break  # Non-rate-limit error, don't retry

    if not revisions_success and max_retries > 0:
        debug_log(
            1,
            f"[{puzz_label}] EXHAUSTED all {max_retries} retries fetching revisions - giving up",
        )
        result["error"] = True

    # Get sheet count from Sheets API (with retry on rate limit)
    sheetcount_success = False
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            spreadsheet = (
                sheetsservice.spreadsheets()
                .get(spreadsheetId=myfileid, fields="sheets.properties.title")
                .execute(http=threadsafe_http)
            )
            # The built-in Summary tab is not counted, as in the add-on's
            # num_sheets, so the number means what it did before that tab.
            result["sheetcount"] = len([
                sheet for sheet in spreadsheet.get("sheets", [])
                if sheet.get("properties", {}).get("title") != SUMMARY_SHEET_TITLE
            ])
            debug_log(5, f"[{puzz_label}] Sheet count: {result['sheetcount']}")
            sheetcount_success = True
            break  # Success, exit retry loop
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                _increment_quota_failure()
                debug_log(
                    3,
                    f"[{puzz_label}] Rate limit hit getting sheet count, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(1, f"[{puzz_label}] Error getting sheet count: {e}")
                result["error"] = True
                break  # Non-rate-limit error, don't retry

    if not sheetcount_success and max_retries > 0:
        debug_log(
            1,
            f"[{puzz_label}] EXHAUSTED all {max_retries} retries getting sheet count - giving up",
        )
        result["error"] = True

    return result


def repair_activity_sheet(sheet_id: str, puzzlename: Optional[str] = None) -> bool:
    """
    Repair a corrupt _pb_activity sheet by deleting and recreating it.

    Steps:
      1. Get spreadsheet metadata to find the _pb_activity tab's sheetId
      2. Delete the tab via batchUpdate deleteSheet request
      3. Recreate the tab (hidden + protected + headers)

    Returns True on success, False on failure. Non-fatal.
    Uses the main sheets credentials (no script.projects scope needed).

    Args:
        sheet_id: Google Sheets file ID (drive_id)
        puzzlename: Optional puzzle name for logging
    """
    puzz_label = puzzlename if puzzlename else sheet_id
    debug_log(2, f"[{puzz_label}] repair_activity_sheet start (sheet_id: {sheet_id})")

    if configstruct.get("SKIP_GOOGLE_API") == "true":
        debug_log(3, f"[{puzz_label}] Skipping repair (SKIP_GOOGLE_API)")
        return False

    max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    threadsafe_http = _get_thread_http()

    # ── Step 1: Find the _pb_activity tab's sheetId ───────────────
    activity_tab_id = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            spreadsheet = sheetsservice.spreadsheets().get(
                spreadsheetId=sheet_id,
                fields="sheets.properties",
            ).execute(http=threadsafe_http)

            for sheet in spreadsheet.get("sheets", []):
                props = sheet.get("properties", {})
                if props.get("title") == _ACTIVITY_SHEET_NAME:
                    activity_tab_id = props["sheetId"]
                    break
            break  # Success (even if tab not found)
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                _increment_quota_failure()
                debug_log(3, f"[{puzz_label}] Rate limit getting metadata, waiting {retry_delay}s (attempt {attempt + 1}/{max_retries})")
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(1, f"[{puzz_label}] Failed to get spreadsheet metadata: {e}")
                return False
    else:
        debug_log(1, f"[{puzz_label}] EXHAUSTED retries getting spreadsheet metadata")
        return False

    # ── Step 2: Delete the existing tab (if found) ────────────────
    if activity_tab_id is not None:
        for attempt in range(max_retries):
            try:
                _rate_limiter.acquire()
                sheetsservice.spreadsheets().batchUpdate(
                    spreadsheetId=sheet_id,
                    body={"requests": [{
                        "deleteSheet": {"sheetId": activity_tab_id}
                    }]},
                ).execute(http=threadsafe_http)
                debug_log(2, f"[{puzz_label}] Deleted corrupt _pb_activity tab (sheetId={activity_tab_id})")
                break
            except Exception as e:
                if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                    _increment_quota_failure()
                    debug_log(3, f"[{puzz_label}] Rate limit deleting tab, waiting {retry_delay}s (attempt {attempt + 1}/{max_retries})")
                    time.sleep(retry_delay * random.uniform(0.5, 1.5))
                else:
                    debug_log(1, f"[{puzz_label}] Failed to delete _pb_activity tab: {e}")
                    return False
        else:
            debug_log(1, f"[{puzz_label}] EXHAUSTED retries deleting _pb_activity tab")
            return False
    else:
        debug_log(3, f"[{puzz_label}] _pb_activity tab not found — will create fresh")

    # ── Step 3: Recreate the tab (hidden + protected + headers) ───
    try:
        _rate_limiter.acquire()
        add_result = sheetsservice.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{
                "addSheet": {
                    "properties": {
                        "title": _ACTIVITY_SHEET_NAME,
                        "hidden": True,
                    }
                }
            }]},
        ).execute(http=threadsafe_http)

        new_sheet_id = add_result["replies"][0]["addSheet"]["properties"]["sheetId"]

        # Write headers
        _rate_limiter.acquire()
        sheetsservice.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"{_ACTIVITY_SHEET_NAME}!A1:C1",
            valueInputOption="RAW",
            body={"values": [["editor", "timestamp", "num_sheets"]]},
        ).execute(http=threadsafe_http)

        # Add warning-only protection
        _rate_limiter.acquire()
        sheetsservice.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{
                "addProtectedRange": {
                    "protectedRange": {
                        "range": {"sheetId": new_sheet_id},
                        "description": "Managed by Puzzleboss — do not edit manually.",
                        "warningOnly": True,
                    }
                }
            }]},
        ).execute(http=threadsafe_http)

        debug_log(2, f"[{puzz_label}] Recreated _pb_activity sheet successfully")
        return True

    except Exception as e:
        debug_log(1, f"[{puzz_label}] Failed to recreate _pb_activity sheet: {e}")
        return False


def create_round_folder(foldername):
    """Create a Google Drive folder for a round. Returns the folder ID."""
    debug_log(4, f"start with foldername: {foldername}")

    if configstruct["SKIP_GOOGLE_API"] == "true":
        debug_log(3, "google round folder creation skipped by config.")
        return "xxxskippedbyconfigxxx"

    initdrive()

    file_metadata = {
        "name": foldername,
        "mimeType": "application/vnd.google-apps.folder",
        "parents": [pblib.huntfolderid],
    }

    max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    folder_file = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            folder_file = service.files().create(body=file_metadata, fields="id").execute()
            debug_log(4, f"folder id returned: {folder_file.get('id')}")
            break  # Success
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                debug_log(
                    3,
                    f"Rate limit hit creating round folder, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(0, f"Error creating round folder: {e}")
                sys.exit(255)

    if folder_file is None:
        debug_log(
            0,
            f"EXHAUSTED all {max_retries} retries creating round folder - giving up",
        )
        sys.exit(255)

    return folder_file.get("id")


def delete_puzzle_sheet(sheetid):
    """Trash a puzzle sheet in Google Drive. Returns 0 on success, 255 on error."""
    debug_log(4, f"start delete with sheet id: {sheetid}")

    initdrive()

    body_value = {"trashed": True}

    try:
        _rate_limiter.acquire()
        service.files().update(fileId=sheetid, body=body_value).execute()

    except Exception as e:
        debug_log(1, f"Delete failed for sheet {sheetid}. Error is {e}.")
        return 255

    return 0


def create_puzzle_sheet(parentfolder, puzzledict):
    """Create a Google Sheet for a puzzle with metadata, work sheets, and permissions. Returns sheet ID."""
    return create_puzzle_sheet_with_tracking(parentfolder, puzzledict)[0]


def create_puzzle_sheet_with_tracking(parentfolder, puzzledict):
    """Create a Google Sheet for a puzzle with metadata, work sheets, and permissions.

    Returns (sheet_id, tracked). tracked is True when the sheet was copied
    from the tracked template (PUZZLE_SHEET_TEMPLATE_ID), so it already has
    the bound Apps Script tracker and an empty _pb_activity tab and needs no
    Apps Script API activation. Otherwise the source is, as before, the
    SHEETS_TEMPLATE_ID copy or a blank spreadsheet ("none").
    """
    debug_log(
        4, f"start with parentfolder: {parentfolder}, puzzledict {puzzledict}"
    )
    name = puzzledict["name"]

    if configstruct["SKIP_GOOGLE_API"] == "true":
        debug_log(3, "google puzzle creation skipped by config.")
        return "xxxskippedbyconfigxxx", False

    initdrive()

    file_metadata = {
        "name": name,
        "parents": [parentfolder],
        "mimeType": "application/vnd.google-apps.spreadsheet",
    }

    max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    # Source of the new file: the tracked template if configured, else the
    # legacy SHEETS_TEMPLATE_ID copy, else ("none") a blank spreadsheet.
    tracked_source = tracked_template_id()
    legacy_source = None if configstruct["SHEETS_TEMPLATE_ID"] == "none" else configstruct["SHEETS_TEMPLATE_ID"]
    source_id = tracked_source or legacy_source
    tracked = bool(tracked_source)

    # Create/copy file with retry logic
    sheet_file = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            if source_id is None:
                sheet_file = service.files().create(body=file_metadata, fields="id").execute()
                debug_log(4, f"file ID returned from creation: {sheet_file.get('id')}")
            else:
                sheet_file = (
                    service.files()
                    .copy(
                        body=file_metadata,
                        fileId=source_id,
                        fields="id",
                    )
                    .execute()
                )
                debug_log(4, f"file ID returned from copy of {source_id}: {sheet_file.get('id')}")
            break  # Success
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                debug_log(
                    3,
                    f"Rate limit hit creating file, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            elif tracked:
                # The tracked template is gone or unreadable. Don't take the
                # API worker down over it: make the sheet the old way, and
                # step 4 will activate it through the Apps Script API.
                debug_log(
                    1,
                    f"Could not copy tracked sheet template {source_id} (PUZZLE_SHEET_TEMPLATE_ID): {e}. "
                    "Falling back to untracked sheet creation; rebuild the template from config.php",
                )
                tracked = False
                source_id = legacy_source
            else:
                debug_log(0, f"Error creating puzzle sheet file: {e}")
                sys.exit(255)

    if sheet_file is None:
        debug_log(
            0,
            f"EXHAUSTED all {max_retries} retries creating puzzle sheet - giving up",
        )
        sys.exit(255)

    # Now let's set initial contents. What the new file already has depends
    # on where it came from (blank: one default tab; current tracked template:
    # everything; a template built before the Summary tab existed, or a
    # SHEETS_TEMPLATE_ID copy: Metadata and Work only), so read its tabs and
    # add or adjust whatever is missing.
    layout = _read_sheet_layout(sheet_file.get("id"), name, max_retries, retry_delay)
    if layout is None:
        # Could not read it. A blank file has exactly the default tab (id 0);
        # a copy is taken to have Work (0) and Metadata (1), and the Summary
        # tab is left alone because adding one that exists would fail.
        debug_log(2, f"[{name}] Could not read the new sheet's tabs; assuming the "
                  f"{'blank' if source_id is None else 'template'} layout"
                  f"{'' if source_id is None else ' and leaving the Summary tab as it is'}")
        layout = [{"sheetId": _TEMPLATE_WORK_SHEET_ID, "title": "Work"}]
        if source_id is not None:
            layout.insert(0, {"sheetId": _TEMPLATE_METADATA_SHEET_ID, "title": "Metadata"})
        add_summary = source_id is None
    else:
        add_summary = True

    requests = _tab_layout_requests(layout, add_summary=add_summary)

    # Set format of metadata sheet
    requests.append(
        {
            "updateDimensionProperties": {
                "properties": {"pixelSize": 150},
                "range": {
                    "sheetId": 1,
                    "dimension": "COLUMNS",
                    "startIndex": 0,
                    "endIndex": 1,
                },
                "fields": "pixelSize",
            }
        }
    )
    requests.append(
        {
            "updateDimensionProperties": {
                "properties": {"pixelSize": 1000},
                "range": {
                    "sheetId": 1,
                    "dimension": "COLUMNS",
                    "startIndex": 1,
                    "endIndex": 2,
                },
                "fields": "pixelSize",
            }
        }
    )

    def hyperlink(url, label=None):
        return f'=HYPERLINK("{url}", "{label or url}")'

    # Set content of metadata sheet
    requests.append(
        {
            "updateCells": {
                "range": {
                    "sheetId": 1,
                    "startRowIndex": 0,
                    "startColumnIndex": 0,
                    "endRowIndex": 7,
                    "endColumnIndex": 2,
                },
                "fields": "userEnteredValue, effectiveValue, textFormatRuns",
                "rows": [
                    {
                        "values": [
                            {
                                "userEnteredValue": {"stringValue": "Round Name:"},
                                "userEnteredFormat": {"textFormat": {"bold": True}},
                            },
                            {
                                "userEnteredValue": {
                                    "stringValue": puzzledict["roundname"]
                                }
                            },
                        ]
                    },
                    {
                        "values": [
                            {
                                "userEnteredValue": {"stringValue": "Puzzle Name:"},
                                "userEnteredFormat": {"textFormat": {"bold": True}},
                            },
                            {"userEnteredValue": {"stringValue": puzzledict["name"]}},
                        ]
                    },
                    {
                        "values": [
                            {
                                "userEnteredValue": {"stringValue": "Puzzle URL:"},
                                "userEnteredFormat": {"textFormat": {"bold": True}},
                            },
                            {
                                "userEnteredValue": {
                                    "formulaValue": hyperlink(puzzledict["puzzle_uri"])
                                }
                            },
                        ]
                    },
                    {
                        "values": [
                            {
                                "userEnteredValue": {"stringValue": "Discord Channel:"},
                                "userEnteredFormat": {"textFormat": {"bold": True}},
                            },
                            {
                                "userEnteredValue": {
                                    "formulaValue": hyperlink(
                                        puzzledict["chat_uri"],
                                        label="#" + puzzledict["name"],
                                    )
                                },
                                "userEnteredFormat": {
                                    "textFormat": {
                                        "fontFamily": "Roboto Mono",
                                    },
                                },
                            },
                        ]
                    },
                    {
                        "values": [
                            {
                                "userEnteredValue": {
                                    "stringValue": "NO SPOILERS HERE PLEASE"
                                }
                            }
                        ]
                    },
                    {
                        "values": [
                            {
                                "userEnteredValue": {
                                    "stringValue": "Use the Work tab for work (add tabs as needed) and keep the Summary tab current for anyone joining."
                                }
                            }
                        ]
                    },
                    {"values": [_color_palette_cell_value()]},
                ],
            }
        }
    )

    body = {"requests": requests}

    debug_log(
        4, f"Sheets api batchupdate request id: {sheet_file.get('id')} body {body}"
    )

    # Batch update with retry logic
    response = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            response = (
                sheetsservice.spreadsheets()
                .batchUpdate(spreadsheetId=sheet_file.get("id"), body=body)
                .execute()
            )
            debug_log(
                5, f"Response from sheetservice.spreadsheets.batchUpdate: {response}"
            )
            break  # Success
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                debug_log(
                    3,
                    f"Rate limit hit on batchUpdate, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(0, f"Error in batchUpdate for puzzle sheet: {e}")
                sys.exit(255)

    if response is None:
        debug_log(
            0, f"EXHAUSTED all {max_retries} retries on batchUpdate - giving up"
        )
        sys.exit(255)

    permission = {
        "role": "writer",
        "type": "domain",
        "domain": configstruct["DOMAINNAME"],
    }

    # Set permissions with retry logic
    permresp = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            permresp = (
                service.permissions()
                .create(fileId=sheet_file.get("id"), body=permission)
                .execute()
            )
            debug_log(5, f"Response from service.permissions.create: {permresp}")
            break  # Success
        except Exception as e:
            if "429" in str(e) or "RATE_LIMIT_EXCEEDED" in str(e):
                debug_log(
                    3,
                    f"Rate limit hit setting permissions, waiting {retry_delay} seconds (attempt {attempt + 1}/{max_retries})",
                )
                time.sleep(retry_delay * random.uniform(0.5, 1.5))
            else:
                debug_log(0, f"Error setting permissions for puzzle sheet: {e}")
                sys.exit(255)

    if permresp is None:
        debug_log(
            0, f"EXHAUSTED all {max_retries} retries setting permissions - giving up"
        )
        sys.exit(255)

    if tracked:
        _clear_copied_activity_rows(sheet_file.get("id"), name, max_retries, retry_delay)

    return sheet_file.get("id"), tracked


def _read_sheet_layout(sheet_id, puzz_label, max_retries, retry_delay):
    """The tabs of a spreadsheet, in tab order, as a list of
    {"sheetId", "title", "rowCount", "columnCount"}; None if it cannot be read.

    One spreadsheets.get per new sheet. Never fatal: the caller falls back to
    the layout it expects.
    """
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            response = sheetsservice.spreadsheets().get(
                spreadsheetId=sheet_id,
                fields="sheets.properties(sheetId,title,index,gridProperties(rowCount,columnCount))",
            ).execute()
            tabs = []
            for sheet in list(response.get("sheets", []) or []):
                props = sheet.get("properties", {})
                grid = props.get("gridProperties", {}) or {}
                tabs.append({
                    # Google omits zero-valued fields: the first tab has no
                    # "index" and sheet id 0 has no "sheetId".
                    "sheetId": int(props.get("sheetId", 0)),
                    "title": str(props.get("title", "")),
                    "index": int(props.get("index", 0)),
                    "rowCount": grid.get("rowCount"),
                    "columnCount": grid.get("columnCount"),
                })
            tabs.sort(key=lambda t: t["index"])
            return tabs or None
        except Exception as e:
            if _is_rate_limit_error(e):
                debug_log(3, f"[{puzz_label}] Rate limit reading sheet tabs, waiting {retry_delay}s "
                          f"(attempt {attempt + 1}/{max_retries}): {e}")
                _retry_sleep(retry_delay, attempt, max_retries)
            else:
                debug_log(2, f"[{puzz_label}] Could not read sheet tabs: {e}")
                return None
    debug_log(2, f"[{puzz_label}] EXHAUSTED retries reading sheet tabs")
    return None


def _property_fields(properties, prefix=""):
    """Field mask naming every leaf of a sheet-properties dict but sheetId."""
    fields = []
    for key, value in properties.items():
        if not prefix and key == "sheetId":
            continue
        label = prefix + "." + key if prefix else key
        fields.append(_property_fields(value, prefix=label) if isinstance(value, dict) else label)
    return ",".join(fields)


def _tab_layout_requests(layout, add_summary=True):
    """batchUpdate requests that turn a new file's tabs into
    Metadata, Summary, Work, (anything else, e.g. hidden _pb_activity).

    layout is what _read_sheet_layout returned for the file. A tab that is
    there is updated, one that is not is added, so the same code serves a
    blank spreadsheet, a copy of the current tracked template, a copy of a
    template built before the Summary tab existed, and a SHEETS_TEMPLATE_ID
    copy. Work is sheet id 0 and Metadata sheet id 1 in all of them (the rest
    of create_puzzle_sheet and the #gid=1 in drive_uri rely on that); Summary
    is found by title, and a Summary tab that is already there is not
    rewritten.
    """
    order = [dict(tab) for tab in layout]
    by_id = {tab["sheetId"]: tab for tab in order}
    requests = []

    def place(tab_id, position, properties):
        """Add or update one tab so it ends up at `position`."""
        position = min(position, len(order))
        tab = by_id.get(tab_id)
        if tab is None:
            properties = dict(properties, sheetId=tab_id, index=position)
            requests.append({"addSheet": {"properties": properties}})
            tab = {"sheetId": tab_id, "title": properties["title"]}
            by_id[tab_id] = tab
            order.insert(position, tab)
            return
        current = order.index(tab)
        position = min(position, len(order) - 1)
        properties = dict(properties, sheetId=tab_id)
        if current != position:
            # updateSheetProperties counts positions as they are before the
            # move, so moving a tab to the right needs one more.
            properties["index"] = position if current > position else position + 1
            order.remove(tab)
            order.insert(position, tab)
        requests.append({"updateSheetProperties": {
            "properties": properties, "fields": _property_fields(properties),
        }})

    place(_TEMPLATE_METADATA_SHEET_ID, 0, {
        "title": "Metadata",
        "gridProperties": {"rowCount": 7, "columnCount": 2, "hideGridlines": True},
    })

    next_position = 1
    summary = next((tab for tab in order if tab["title"] == SUMMARY_SHEET_TITLE), None)
    if summary is not None:
        place(summary["sheetId"], 1, {"title": SUMMARY_SHEET_TITLE})
        next_position = 2
    elif add_summary:
        summary_id = _TEMPLATE_SUMMARY_SHEET_ID
        if summary_id in by_id:
            summary_id = max(by_id) + 1
        place(summary_id, 1, dict(_SUMMARY_SHEET_PROPERTIES))
        requests.extend(_summary_content_requests(summary_id))
        next_position = 2

    # Work: at least WORK_SHEET_MIN_ROWS x WORK_SHEET_MIN_COLUMNS, never
    # smaller than the tab already is.
    work = by_id.get(_TEMPLATE_WORK_SHEET_ID, {})
    place(_TEMPLATE_WORK_SHEET_ID, next_position, {
        "title": "Work",
        "gridProperties": {
            "rowCount": max(int(work.get("rowCount") or 0), WORK_SHEET_MIN_ROWS),
            "columnCount": max(int(work.get("columnCount") or 0), WORK_SHEET_MIN_COLUMNS),
            "frozenRowCount": 1,
        },
    })
    return requests


def _summary_content_requests(sheet_id):
    """Column widths, row heights and the labelled sections of a new Summary tab."""
    bold = {"textFormat": {"bold": True}, "verticalAlignment": "TOP"}
    body = {"wrapStrategy": "WRAP", "verticalAlignment": "TOP"}
    rows = [{"values": [{
        "userEnteredValue": {"stringValue": SUMMARY_SHEET_HEADING},
        "userEnteredFormat": {"textFormat": {"bold": True}},
    }]}]
    for label in SUMMARY_SHEET_SECTIONS:
        rows.append({"values": [
            {"userEnteredValue": {"stringValue": label}, "userEnteredFormat": bold},
            {"userEnteredFormat": body},
        ]})

    def size(dimension, start, end, pixels):
        return {"updateDimensionProperties": {
            "properties": {"pixelSize": pixels},
            "range": {"sheetId": sheet_id, "dimension": dimension, "startIndex": start, "endIndex": end},
            "fields": "pixelSize",
        }}

    return [
        size("COLUMNS", 0, 1, 200),
        size("COLUMNS", 1, 2, 800),
        size("ROWS", 1, 1 + len(SUMMARY_SHEET_SECTIONS), 90),
        {"updateCells": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": 0, "startColumnIndex": 0,
                "endRowIndex": len(rows), "endColumnIndex": 2,
            },
            "fields": "userEnteredValue,userEnteredFormat.textFormat.bold,"
                      "userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment",
            "rows": rows,
        }},
    ]


def _clear_copied_activity_rows(sheet_id, puzz_label, max_retries, retry_delay):
    """Empty _pb_activity below its header row in a fresh template copy.

    The template is private to the impersonated user, so its _pb_activity
    should never hold a row; but if anyone ever edits it (opening it to check
    the tracker is enough), the onEdit trigger records them there and every
    later copy would inherit that row, crediting them on each new puzzle.
    One values.clear per sheet is cheap insurance against that. Non-fatal: a
    failure is logged and the sheet is still treated as tracked.
    """
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            sheetsservice.spreadsheets().values().clear(
                spreadsheetId=sheet_id,
                range=f"{_ACTIVITY_SHEET_NAME}!A2:C",
                body={},
            ).execute()
            debug_log(4, f"[{puzz_label}] Cleared copied _pb_activity rows")
            return True
        except Exception as e:
            if _is_rate_limit_error(e):
                debug_log(3, f"[{puzz_label}] Rate limit clearing _pb_activity, waiting {retry_delay}s "
                          f"(attempt {attempt + 1}/{max_retries}): {e}")
                _retry_sleep(retry_delay, attempt, max_retries)
            else:
                debug_log(2, f"[{puzz_label}] Could not clear copied _pb_activity rows: {e}")
                return False
    debug_log(2, f"[{puzz_label}] EXHAUSTED retries clearing copied _pb_activity rows")
    return False


# ── Apps Script code pushed to container-bound script projects ──────
# This is the simple onEdit trigger that writes editor activity to a
# hidden '_pb_activity' sheet. It's pushed to each puzzle sheet when
# activate_puzzle_sheet_via_api() is called with no custom code configured.
#
# Why use a hidden sheet for tracking?
# Simple triggers can write to sheets without requiring user authorization.
# The hidden sheet approach allows activity tracking to work immediately
# without any user authorization prompts.
_APPS_SCRIPT_ONEDIT_CODE = r"""
/**
 * PB Activity Tracker — simple onEdit trigger.
 * Writes editor activity to a '_pb_activity' sheet.
 * No authorization required (runs as simple trigger).
 *
 * The _pb_activity sheet is pre-created, hidden, and warning-protected
 * by the Puzzleboss service account. If somehow missing, the trigger
 * will create it (but it won't be hidden in that case).
 */

var ACTIVITY_SHEET_NAME = '_pb_activity';
var SUMMARY_SHEET_NAME = 'Summary';

/**
 * Simple trigger — fires on every manual edit.
 * Records the editor's email and Unix timestamp.
 * One row per editor, updated in place on subsequent edits.
 */
function onEdit(e) {
  try {
    var ss = SpreadsheetApp.getActiveSpreadsheet();
    var actSheet = ss.getSheetByName(ACTIVITY_SHEET_NAME);

    // Fallback: create the sheet if it doesn't exist (shouldn't happen
    // in normal flow — the service account pre-creates it)
    if (!actSheet) {
      actSheet = ss.insertSheet(ACTIVITY_SHEET_NAME);
      actSheet.getRange('A1').setValue('editor');
      actSheet.getRange('B1').setValue('timestamp');
      actSheet.getRange('C1').setValue('num_sheets');
    }

    // Get editor info — simple triggers can access e.user in Sheets
    var editor = '';
    if (e && e.user) {
      editor = e.user.getEmail();
    }
    if (!editor) {
      try {
        editor = Session.getActiveUser().getEmail();
      } catch(ex) {
        editor = 'unknown';
      }
    }

    var now = Math.floor(Date.now() / 1000);
    // Count sheets, excluding the activity sheet itself and the built-in
    // Summary tab (so the count is the same as before Summary existed)
    var numSheets = ss.getSheets().length - 1;
    if (ss.getSheetByName(SUMMARY_SHEET_NAME)) {
      numSheets -= 1;
    }

    // Update or insert editor row (use toString for safe comparison)
    var data = actSheet.getDataRange().getValues();
    var found = false;
    for (var i = 1; i < data.length; i++) {
      if (String(data[i][0]).trim() === String(editor).trim()) {
        actSheet.getRange(i + 1, 2).setValue(now);
        actSheet.getRange(i + 1, 3).setValue(numSheets);
        found = true;
        break;
      }
    }
    if (!found) {
      var lastRow = actSheet.getLastRow() + 1;
      actSheet.getRange(lastRow, 1).setValue(editor);
      actSheet.getRange(lastRow, 2).setValue(now);
      actSheet.getRange(lastRow, 3).setValue(numSheets);
    }
  } catch(err) {
    // Simple triggers can't easily log errors — silently fail
  }
}
"""

_APPS_SCRIPT_MANIFEST = json.dumps({
    "timeZone": "America/New_York",
    "exceptionLogging": "STACKDRIVER",
    "runtimeVersion": "V8",
})

_ACTIVITY_SHEET_NAME = "_pb_activity"
_ACTIVITY_HEADERS = ["editor", "timestamp", "num_sheets"]

# Fixed sheet ids (gids) of a template built by build_sheet_template(). The
# copy path in create_puzzle_sheet() addresses Work as 0 and Metadata as 1,
# and Drive's files().copy keeps sheet ids, so a template must use these.
_TEMPLATE_WORK_SHEET_ID = 0
_TEMPLATE_METADATA_SHEET_ID = 1
_TEMPLATE_ACTIVITY_SHEET_ID = 2
_TEMPLATE_SUMMARY_SHEET_ID = 3

# A new Work tab is this big (a tab that is already bigger is left alone).
# It used to be 100 rows, and puzzles ran off the end.
WORK_SHEET_MIN_ROWS = 1000
WORK_SHEET_MIN_COLUMNS = 26

# The Summary tab: what someone joining the puzzle reads first, kept current
# by whoever is working it. Sits between Metadata and Work. The add-on does
# not count it in num_sheets (see onEdit), so sheetcount is unchanged by it.
SUMMARY_SHEET_TITLE = "Summary"
SUMMARY_SHEET_HEADING = "Summary — keep this current"
SUMMARY_SHEET_SECTIONS = [
    "Where we are",
    "What we've tried",
    "Stuck on / what we need",
    "Next steps",
]
_SUMMARY_SHEET_PROPERTIES = {
    "title": SUMMARY_SHEET_TITLE,
    "gridProperties": {"rowCount": 20, "columnCount": 2},
}

SHEET_TEMPLATE_TITLE = "Puzzleboss puzzle sheet template (do not edit)"

# Outcomes of try_activate_puzzle_sheet() / build_sheet_template().
ACTIVATION_ACTIVATED = "activated"
ACTIVATION_RATE_LIMITED = "rate_limited"
ACTIVATION_FAILED = "failed"
ACTIVATION_SKIPPED = "skipped"


def _is_rate_limit_error(e) -> bool:
    """True for Google's quota refusals: 429 / RATE_LIMIT_EXCEEDED, and the
    RESOURCE_EXHAUSTED that the Apps Script API returns once one user has
    created too many script projects."""
    text = str(e)
    return "429" in text or "RATE_LIMIT_EXCEEDED" in text or "RESOURCE_EXHAUSTED" in text


def _retry_sleep(retry_delay, attempt, max_retries):
    """Sleep between attempts, never after the last one."""
    if attempt < max_retries - 1:
        time.sleep(retry_delay * random.uniform(0.5, 1.5))


def _resolve_addon_source(puzz_label):
    """The (code, manifest) pair to push: GOOGLE_APPS_SCRIPT_CODE /
    GOOGLE_APPS_SCRIPT_MANIFEST from config, else the built-in defaults."""
    addon_code = configstruct.get("GOOGLE_APPS_SCRIPT_CODE", "").strip()
    addon_manifest = configstruct.get("GOOGLE_APPS_SCRIPT_MANIFEST", "").strip()

    if not addon_code:
        addon_code = _APPS_SCRIPT_ONEDIT_CODE
        debug_log(4, f"[{puzz_label}] Using default onEdit activity tracker")
    else:
        debug_log(3, f"[{puzz_label}] Using custom Apps Script code from config (GOOGLE_APPS_SCRIPT_CODE)")

    if not addon_manifest:
        addon_manifest = _APPS_SCRIPT_MANIFEST
    else:
        # Validate manifest is parseable JSON
        try:
            json.loads(addon_manifest)
        except json.JSONDecodeError as e:
            debug_log(1, f"[{puzz_label}] GOOGLE_APPS_SCRIPT_MANIFEST is invalid JSON ({e}), using default")
            addon_manifest = _APPS_SCRIPT_MANIFEST
    return addon_code, addon_manifest


def _get_script_service(puzz_label):
    """Return the cached Apps Script API client (script.projects scope), or
    None if it cannot be built."""
    global _script_service
    with _script_service_lock:
        if _script_service is None:
            sa_info = _get_service_account_info()
            subject = _get_impersonation_subject()
            if not sa_info or not subject:
                debug_log(1, f"[{puzz_label}] Cannot activate via API — service account not configured")
                return None
            try:
                api_creds = service_account.Credentials.from_service_account_info(
                    sa_info,
                    scopes=[
                        "https://www.googleapis.com/auth/drive",
                        "https://www.googleapis.com/auth/spreadsheets",
                        "https://www.googleapis.com/auth/script.projects",
                    ],
                    subject=subject,
                )
                api_creds.refresh(Request())
                _script_service = build("script", "v1", credentials=api_creds)
                debug_log(3, f"[{puzz_label}] Created and cached Apps Script service client")
            except Exception as e:
                debug_log(1, f"[{puzz_label}] Failed to create API credentials: {e}")
                return None
        return _script_service


def _create_bound_script(script_service, sheet_id, puzz_label, max_retries, retry_delay, result):
    """projects.create a container-bound script on sheet_id. Returns the
    script id, or None with result["status"]/["error"] set.

    This is the call Google throttles per impersonated user (roughly 25 an
    hour, then 429 RESOURCE_EXHAUSTED). Grafana alerts match the
    "EXHAUSTED retries creating script" line below, so keep its wording.
    """
    last_error = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            project = script_service.projects().create(body={
                "title": "Puzzle Tools",
                "parentId": sheet_id,
            }).execute()
            script_id = project["scriptId"]
            debug_log(3, f"[{puzz_label}] Created script project {script_id}")
            return script_id
        except Exception as e:
            if _is_rate_limit_error(e):
                _increment_quota_failure()
                result["rate_limited_hits"] += 1
                last_error = str(e)
                debug_log(2, f"[{puzz_label}] Rate limit creating script, waiting {retry_delay}s "
                          f"(attempt {attempt + 1}/{max_retries}): {e}")
                _retry_sleep(retry_delay, attempt, max_retries)
            else:
                debug_log(1, f"[{puzz_label}] Failed to create script project: {e}")
                result["status"] = ACTIVATION_FAILED
                result["error"] = str(e)
                return None
    debug_log(1, f"[{puzz_label}] EXHAUSTED retries creating script project "
              f"({max_retries} attempts); last error: {last_error}")
    result["status"] = ACTIVATION_RATE_LIMITED
    result["error"] = last_error
    return None


def _push_script_content(script_service, script_id, puzz_label, max_retries, retry_delay, result):
    """updateContent the add-on code onto script_id. Returns True on success,
    else False with result["status"]/["error"] set."""
    addon_code, addon_manifest = _resolve_addon_source(puzz_label)
    last_error = None
    for attempt in range(max_retries):
        try:
            _rate_limiter.acquire()
            script_service.projects().updateContent(
                scriptId=script_id,
                body={
                    "files": [
                        {"name": "Code", "type": "SERVER_JS",
                         "source": addon_code},
                        {"name": "appsscript", "type": "JSON",
                         "source": addon_manifest},
                    ]
                }
            ).execute()
            debug_log(3, f"[{puzz_label}] Pushed Apps Script code to script {script_id} ({len(addon_code)} chars)")
            return True
        except Exception as e:
            if _is_rate_limit_error(e):
                _increment_quota_failure()
                result["rate_limited_hits"] += 1
                last_error = str(e)
                debug_log(2, f"[{puzz_label}] Rate limit pushing code, waiting {retry_delay}s "
                          f"(attempt {attempt + 1}/{max_retries}): {e}")
                _retry_sleep(retry_delay, attempt, max_retries)
            else:
                debug_log(1, f"[{puzz_label}] Failed to push script code: {e}")
                result["status"] = ACTIVATION_FAILED
                result["error"] = str(e)
                return False
    debug_log(1, f"[{puzz_label}] EXHAUSTED retries pushing script code "
              f"({max_retries} attempts); last error: {last_error}")
    result["status"] = ACTIVATION_RATE_LIMITED
    result["error"] = last_error
    return False


def _head_and_protect_activity_tab(sheet_id, tab_sheet_id):
    """Write the header row of _pb_activity and add warning-only protection."""
    _rate_limiter.acquire()
    sheetsservice.spreadsheets().values().update(
        spreadsheetId=sheet_id,
        range=f"{_ACTIVITY_SHEET_NAME}!A1:C1",
        valueInputOption="RAW",
        body={"values": [_ACTIVITY_HEADERS]}
    ).execute()

    _rate_limiter.acquire()
    sheetsservice.spreadsheets().batchUpdate(
        spreadsheetId=sheet_id,
        body={"requests": [{
            "addProtectedRange": {
                "protectedRange": {
                    "range": {"sheetId": tab_sheet_id},
                    "description": "Managed by Puzzleboss — do not edit manually.",
                    "warningOnly": True,
                }
            }
        }]}
    ).execute()


def _new_result():
    return {"status": None, "error": None, "rate_limited_hits": 0}


def try_activate_puzzle_sheet(sheet_id: str, puzzlename: Optional[str] = None,
                              max_retries: Optional[int] = None) -> dict:
    """
    Activate puzzle tools/tracking via the official Apps Script API, and say
    how it went.

    Creates a container-bound Apps Script project on the spreadsheet and
    pushes configurable Apps Script code. The code can be customized via
    config values:
      - GOOGLE_APPS_SCRIPT_CODE: The Apps Script code to deploy (falls back to
        default onEdit activity tracker if not set)
      - GOOGLE_APPS_SCRIPT_MANIFEST: The appsscript.json manifest (falls back
        to default if not set)
    Then pre-creates the hidden, warning-protected _pb_activity tab.

    Uses the existing service account with Domain-Wide Delegation.
    Requires the 'https://www.googleapis.com/auth/script.projects'
    scope in the DWD config and the Apps Script API enabled in
    Google Cloud Console.

    Args:
        sheet_id: Google Sheets file ID (drive_id)
        puzzlename: Optional puzzle name for logging
        max_retries: attempts per Google call on a quota refusal. Defaults to
            BIGJIMMY_QUOTAFAIL_MAX_RETRIES. Callers that must not block (the
            bigjimmy retry, activate_all) pass a small number.

    Returns a dict:
        status: "activated", "rate_limited" (Google kept refusing with 429),
            "failed" (any other error) or "skipped" (SKIP_GOOGLE_API)
        error: Google's error text, or None
        rate_limited_hits: how many 429s this call received
    """
    result = _new_result()
    puzz_label = puzzlename if puzzlename else sheet_id
    debug_log(4, f"[{puzz_label}] activate_puzzle_sheet_via_api start (sheet_id: {sheet_id})")

    if configstruct.get("SKIP_GOOGLE_API") == "true":
        debug_log(3, f"[{puzz_label}] Skipping API activation (SKIP_GOOGLE_API)")
        result["status"] = ACTIVATION_SKIPPED
        return result

    if max_retries is None:
        max_retries = int(configstruct.get("BIGJIMMY_QUOTAFAIL_MAX_RETRIES", _DEFAULT_MAX_RETRIES))
    max_retries = max(1, int(max_retries))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    script_service = _get_script_service(puzz_label)
    if script_service is None:
        result["status"] = ACTIVATION_FAILED
        result["error"] = "Apps Script API client unavailable"
        return result

    # ── Step 1: Create container-bound script project ──────────────
    script_id = _create_bound_script(script_service, sheet_id, puzz_label, max_retries, retry_delay, result)
    if script_id is None:
        return result

    # ── Step 2: Push Apps Script code ───────────────────────────────
    if not _push_script_content(script_service, script_id, puzz_label, max_retries, retry_delay, result):
        return result

    # ── Step 3: Pre-create _pb_activity sheet (hidden + protected) ─
    # Reuse the module-level sheetsservice instead of build()ing a new one.
    try:
        _rate_limiter.acquire()
        add_result = sheetsservice.spreadsheets().batchUpdate(
            spreadsheetId=sheet_id,
            body={"requests": [{
                "addSheet": {
                    "properties": {
                        "title": _ACTIVITY_SHEET_NAME,
                        "hidden": True,
                    }
                }
            }]}
        ).execute()

        activity_sheet_id = add_result["replies"][0]["addSheet"]["properties"]["sheetId"]
        _head_and_protect_activity_tab(sheet_id, activity_sheet_id)
        debug_log(3, f"[{puzz_label}] Created hidden + protected _pb_activity sheet")

    except Exception as e:
        # Non-fatal — the onEdit trigger will create _pb_activity if missing
        debug_log(2, f"[{puzz_label}] Could not pre-create _pb_activity sheet: {e} "
                  "(trigger will create it on first edit)")

    debug_log(3, f"[{puzz_label}] Apps Script API activation complete (script_id={script_id})")
    result["status"] = ACTIVATION_ACTIVATED
    return result


def activate_puzzle_sheet_via_api(sheet_id: str, puzzlename: Optional[str] = None,
                                  max_retries: Optional[int] = None) -> bool:
    """
    Activate puzzle tools/tracking via the Apps Script API (see
    try_activate_puzzle_sheet). Returns True on success, False on failure.
    Failures are non-fatal; bigjimmybot falls back to the legacy Revisions
    API for tracking and retries the activation later.
    """
    return try_activate_puzzle_sheet(sheet_id, puzzlename, max_retries)["status"] == ACTIVATION_ACTIVATED


# ── Tracked sheet template ──────────────────────────────────────────
# projects.create is throttled per impersonated user (roughly 25 an hour),
# far below what a hunt creates. Drive's files().copy of a spreadsheet that
# already has the bound tracker copies the script with it, without touching
# that quota. So with PUZZLE_SHEET_TEMPLATE_ID set, create_puzzle_sheet()
# copies this template and the copy is tracked from birth.


def tracked_template_id() -> str:
    """The tracked template's file id (PUZZLE_SHEET_TEMPLATE_ID), or ""."""
    value = str(configstruct.get("PUZZLE_SHEET_TEMPLATE_ID", "") or "").strip()
    if value.lower() == "none":
        return ""
    return value


def build_sheet_template(max_retries: Optional[int] = None) -> dict:
    """
    Build a new tracked template spreadsheet: the Metadata/Summary/Work
    layout the copy path in create_puzzle_sheet() expects, the hidden protected
    _pb_activity tab with headers, and a bound script carrying the current
    GOOGLE_APPS_SCRIPT_CODE (one projects.create).

    The template is created in the impersonated user's own My Drive root and
    shared with no one, so solvers never open it (copies are cleared anyway,
    see create_puzzle_sheet).

    Returns {"status", "error", "rate_limited_hits", "template_id", "script_id"}.
    On failure the half-built spreadsheet is trashed. Does not write config:
    the caller stores template_id / script_id.
    """
    result = _new_result()
    result["template_id"] = None
    result["script_id"] = None
    label = "sheet template"

    if configstruct.get("SKIP_GOOGLE_API") == "true":
        result["status"] = ACTIVATION_SKIPPED
        return result

    if max_retries is None:
        max_retries = 2
    max_retries = max(1, int(max_retries))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    initdrive()
    script_service = _get_script_service(label)
    if script_service is None:
        result["status"] = ACTIVATION_FAILED
        result["error"] = "Apps Script API client unavailable"
        return result

    try:
        _rate_limiter.acquire()
        created = sheetsservice.spreadsheets().create(
            body={
                "properties": {"title": SHEET_TEMPLATE_TITLE},
                "sheets": [
                    {"properties": {
                        "sheetId": _TEMPLATE_METADATA_SHEET_ID, "title": "Metadata", "index": 0,
                        "gridProperties": {"rowCount": 7, "columnCount": 2, "hideGridlines": True},
                    }},
                    {"properties": dict(
                        _SUMMARY_SHEET_PROPERTIES, sheetId=_TEMPLATE_SUMMARY_SHEET_ID, index=1,
                    )},
                    {"properties": {
                        "sheetId": _TEMPLATE_WORK_SHEET_ID, "title": "Work", "index": 2,
                        "gridProperties": {
                            "rowCount": WORK_SHEET_MIN_ROWS, "columnCount": WORK_SHEET_MIN_COLUMNS,
                            "frozenRowCount": 1,
                        },
                    }},
                    {"properties": {
                        "sheetId": _TEMPLATE_ACTIVITY_SHEET_ID, "title": _ACTIVITY_SHEET_NAME,
                        "index": 3, "hidden": True,
                    }},
                ],
            },
            fields="spreadsheetId",
        ).execute()
        template_id = created["spreadsheetId"]
    except Exception as e:
        debug_log(1, f"[{label}] Failed to create template spreadsheet: {e}")
        result["status"] = ACTIVATION_RATE_LIMITED if _is_rate_limit_error(e) else ACTIVATION_FAILED
        result["error"] = str(e)
        return result

    debug_log(3, f"[{label}] Created template spreadsheet {template_id}")

    try:
        _head_and_protect_activity_tab(template_id, _TEMPLATE_ACTIVITY_SHEET_ID)
        _rate_limiter.acquire()
        sheetsservice.spreadsheets().batchUpdate(
            spreadsheetId=template_id,
            body={"requests": _summary_content_requests(_TEMPLATE_SUMMARY_SHEET_ID)},
        ).execute()
    except Exception as e:
        debug_log(1, f"[{label}] Failed to set up _pb_activity and Summary on the template: {e}")
        result["status"] = ACTIVATION_RATE_LIMITED if _is_rate_limit_error(e) else ACTIVATION_FAILED
        result["error"] = str(e)
    else:
        script_id = _create_bound_script(script_service, template_id, label, max_retries, retry_delay, result)
        if script_id is not None and _push_script_content(
            script_service, script_id, label, max_retries, retry_delay, result
        ):
            result["status"] = ACTIVATION_ACTIVATED
            result["template_id"] = template_id
            result["script_id"] = script_id
            debug_log(2, f"[{label}] Tracked sheet template built: {template_id} (script {script_id})")
            return result

    debug_log(1, f"[{label}] Template build failed ({result['status']}): {result['error']}; "
              f"trashing half-built spreadsheet {template_id}")
    delete_puzzle_sheet(template_id)
    return result


def refresh_sheet_template_script(script_id: str, max_retries: Optional[int] = None) -> dict:
    """Push the current GOOGLE_APPS_SCRIPT_CODE / manifest onto the existing
    template's bound script (updateContent only: no projects.create, so the
    per-user creation quota is not touched). Later copies get the new code;
    sheets already copied keep theirs.

    Returns {"status", "error", "rate_limited_hits"}. Status "failed" means
    the script could not be updated (for example it no longer exists) and the
    template should be rebuilt.
    """
    result = _new_result()
    label = "sheet template"
    if configstruct.get("SKIP_GOOGLE_API") == "true":
        result["status"] = ACTIVATION_SKIPPED
        return result
    if max_retries is None:
        max_retries = 2
    max_retries = max(1, int(max_retries))
    retry_delay = int(configstruct.get("BIGJIMMY_QUOTAFAIL_DELAY", _DEFAULT_RETRY_DELAY_SECONDS))

    script_service = _get_script_service(label)
    if script_service is None:
        result["status"] = ACTIVATION_FAILED
        result["error"] = "Apps Script API client unavailable"
        return result
    if _push_script_content(script_service, script_id, label, max_retries, retry_delay, result):
        result["status"] = ACTIVATION_ACTIVATED
        debug_log(2, f"[{label}] Refreshed template script {script_id} with current GOOGLE_APPS_SCRIPT_CODE")
    return result


def _color_palette_cell_value():
    """Build a cell value with colored-space runs for the sheet color palette row."""
    # From https://sashamaps.net/docs/resources/20-colors/
    colors = [
        # Middle row
        "#e6194B",
        "#f58231",
        "#ffe119",
        "#bfef45",
        "#3cb44b",
        "#42d4f4",
        "#4363d8",
        "#911eb4",
        "#f032e6",
        # Darker tones
        "#800000",
        "#9A6324",
        "#808000",
        "#469990",
        "#000075",
        # Pastels
        "#fabed4",
        "#ffd8b1",
        "#fffac8",
        "#aaffc3",
        "#dcbeff",
    ]
    format_runs = []
    for idx, color in enumerate(colors):
        r, g, b = _hex_to_rgb_triple(color)
        format_runs.append(
            {
                "startIndex": idx,
                "format": {
                    "foregroundColorStyle": {
                        "rgbColor": {"red": r, "green": g, "blue": b},
                    },
                },
            }
        )
    # The string is made of spaces so that the colored text is invisible, just
    # to reduce visual distractions on the sheet.
    return {
        "userEnteredValue": {
            "stringValue": " " * len(colors),
        },
        "textFormatRuns": format_runs,
    }


def _hex_to_rgb_triple(hex_color):
    """Convert '#rrggbb' hex color to (r, g, b) floats in 0-1 range."""
    # hex_color is a hex code, with leading '#', e.g., '#abc123'
    hexes = hex_color[1:3], hex_color[3:5], hex_color[5:7]
    return tuple(int(x, base=16) / 255 for x in hexes)


def account_changes_disabled():
    """True when this deployment must never create, delete or alter Google
    Workspace accounts (config key GOOGLE_ACCOUNT_CHANGES_DISABLED).

    Set in a test environment that runs with the real Workspace credentials:
    it should be able to create sheets and folders, but its solver table is a
    copy, and deleting a "test" solver must not delete a real person's account.
    """
    return str(configstruct.get("GOOGLE_ACCOUNT_CHANGES_DISABLED", "")).strip().lower() == "true"


def provision_new_google_user(username, firstname, lastname, recovery_email=None):
    """Create a Google Workspace account with a random one-time password that
    Google forces the owner to change at their next sign-in, or -- if the
    account already exists because a previous attempt got interrupted before
    the owner completed that forced change -- reissue a fresh one-time
    password onto the existing account. Never touches an account whose owner
    has already set a real password.

    The temp password this returns MUST be delivered out-of-band (email) and
    never persisted to the database: it is intentionally single-use, and the
    email is the only durable record of it.

    Returns (status, temp_password_or_None, message):
      "created"        -- new account made, temp_password is set on it
      "reissued"       -- account existed with the forced-change flag still
                           set (owner never completed first sign-in); a new
                           temp_password was set
      "already_active" -- account exists and the owner already completed
                           their forced password change; nothing was touched,
                           temp_password is None
      "error"          -- provisioning failed; message explains why
    """
    if account_changes_disabled():
        debug_log(2, f"refusing to provision Google account {username}: GOOGLE_ACCOUNT_CHANGES_DISABLED")
        return ("error", None, "Google account changes are disabled in this environment")
    initadmin()
    userservice = build("admin", "directory_v1", credentials=admincreds)
    email = f"{username}@{configstruct['DOMAINNAME']}"
    temp_password = pblib.generate_temp_password()

    userbody = {
        "name": {"familyName": lastname, "givenName": firstname},
        "password": temp_password,
        "primaryEmail": email,
        "changePasswordAtNextLogin": True,
    }
    if recovery_email:
        userbody["recoveryEmail"] = recovery_email

    safe_body = {k: ("REDACTED" if k == "password" else v) for k, v in userbody.items()}
    debug_log(4, f"start for username {username}")
    debug_log(5, f"Attempting to add user with post body: {json.dumps(safe_body)}")

    try:
        _rate_limiter.acquire()
        userservice.users().insert(body=userbody).execute()
        debug_log(4, f"Created new google user {username}")
        return "created", temp_password, "OK"
    except googleapiclient.errors.HttpError as e:
        if e.resp.status != 409:
            msg = json.loads(e.content)["error"]["message"]
            errmsg = f"Error in adding user: {msg}"
            debug_log(1, errmsg)
            return "error", None, errmsg
        debug_log(
            3,
            f"User {username}: account already exists (409); checking whether "
            "the owner has completed their first-login password change",
        )

    # Account already exists. Only touch it if the owner never finished the
    # forced change from a previous (interrupted) provisioning attempt.
    try:
        _rate_limiter.acquire()
        existing = userservice.users().get(userKey=email).execute()
    except googleapiclient.errors.HttpError as e:
        msg = json.loads(e.content)["error"]["message"]
        errmsg = f"Error looking up existing user: {msg}"
        debug_log(1, errmsg)
        return "error", None, errmsg

    if not existing.get("changePasswordAtNextLogin"):
        debug_log(
            3, f"User {username}: account already fully set up; leaving password alone"
        )
        return "already_active", None, "OK"

    result = change_google_user_password(username, temp_password, change_password_at_next_login=True)
    if result != "OK":
        return "error", None, result
    debug_log(4, f"Reissued temp password for existing (not-yet-activated) user {username}")
    return "reissued", temp_password, "OK"


def delete_google_user(username):
    """Delete a Google Workspace user account. Returns 'OK' or error message."""
    debug_log(4, f"start with username {username}")

    if configstruct.get("SKIP_GOOGLE_API") == "true":
        debug_log(3, "google user deletion skipped by config.")
        return "OK"
    if account_changes_disabled():
        # Same outcome as SKIP_GOOGLE_API for this one operation: the solver
        # row goes, the Workspace account is left alone.
        debug_log(2, f"NOT deleting Google account {username}: GOOGLE_ACCOUNT_CHANGES_DISABLED")
        return "OK"

    initadmin()

    userservice = build("admin", "directory_v1", credentials=admincreds)
    email = f"{username}@{configstruct['DOMAINNAME']}"

    try:
        _rate_limiter.acquire()
        userservice.users().delete(userKey=email).execute()
    except googleapiclient.errors.HttpError as e:
        if e.resp.status == 404:
            debug_log(3, f"Google user {username} not found, nothing to delete")
            return "OK"
        msg = json.loads(e.content)["error"]["message"]
        errmsg = f"Error deleting Google user: {msg}"
        debug_log(1, errmsg)
        return errmsg

    return "OK"


def change_google_user_password(username, password, change_password_at_next_login=False):
    """Change a Google Workspace user's password. Returns 'OK' or error message.

    change_password_at_next_login=True marks the new password as one-time:
    used by provision_new_google_user to reissue a temp password on an
    account whose owner never completed their original forced password
    change.
    """
    debug_log(4, f"start with (username, password): {username} REDACTED")
    msg = ""
    if account_changes_disabled():
        debug_log(2, f"refusing to change Google password for {username}: GOOGLE_ACCOUNT_CHANGES_DISABLED")
        return "Google account changes are disabled in this environment"
    initadmin()

    userservice = build("admin", "directory_v1", credentials=admincreds)
    email = f"{username}@{configstruct['DOMAINNAME']}"
    userbody = {"password": password, "primaryEmail": email}
    if change_password_at_next_login:
        userbody["changePasswordAtNextLogin"] = True

    safe_body = {**userbody, "password": "REDACTED"}
    debug_log(5, f"Attempting to change user pass with post body: {json.dumps(safe_body)}")
    try:
        _rate_limiter.acquire()
        changeresponse = (
            userservice.users().update(userKey=email, body=userbody).execute()
        )
    except googleapiclient.errors.HttpError as e:
        msg = json.loads(e.content)["error"]["message"]
        changeresponse = None

    if not changeresponse:
        errmsg = f"Error in changing password: {msg}"
        debug_log(1, errmsg)
        return errmsg

    debug_log(4, f"Changed password for user {username}")

    return "OK"
