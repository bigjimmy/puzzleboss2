"""
Add the tracked sheet template config keys and the sheet-tracking counters.

Background:
    Google throttles Apps Script projects.create per impersonated user (about
    25 an hour, then 429 RESOURCE_EXHAUSTED), so during a hunt most new sheets
    were left without the activity tracker. Copying a spreadsheet that already
    has the bound tracker is not throttled that way. New puzzle sheets are now
    copied from a tracked template when PUZZLE_SHEET_TEMPLATE_ID is set; the
    template is built from config.php ("Build / refresh tracked template"),
    which also fills PUZZLE_SHEET_TEMPLATE_SCRIPT_ID.

    Adds (empty, so behaviour is unchanged until the template is built):
      PUZZLE_SHEET_TEMPLATE_ID, PUZZLE_SHEET_TEMPLATE_SCRIPT_ID
    and BIGJIMMY_ACTIVATION_RETRIES_PER_PASS (2), plus METRICS_METADATA
    entries for the sheet_tracking_* botstats counters so www/metrics.php
    exports them with help text. Fresh installs get all of this from
    scripts/puzzleboss.sql.

Idempotent: safe to re-run. Never overwrites an existing value.
"""

import json

name = "add_sheet_template_config"
description = "Add PUZZLE_SHEET_TEMPLATE_ID / _SCRIPT_ID, BIGJIMMY_ACTIVATION_RETRIES_PER_PASS and sheet_tracking_* metrics metadata"

NEW_KEYS = {
    "PUZZLE_SHEET_TEMPLATE_ID": "",
    "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID": "",
    "BIGJIMMY_ACTIVATION_RETRIES_PER_PASS": "2",
}

NEW_METRICS = {
    "sheet_tracking_activations_total": {
        "type": "counter",
        "description": "Apps Script tracker activations that succeeded (puzzle creation, activate_all, bigjimmy retries)",
    },
    "sheet_tracking_activation_failures_total": {
        "type": "counter",
        "description": "Apps Script tracker activations that gave up (rate-limited or other error)",
    },
    "sheet_tracking_rate_limited_total": {
        "type": "counter",
        "description": "429 / RESOURCE_EXHAUSTED responses from the Apps Script API",
    },
    "sheet_tracking_fallbacks_total": {
        "type": "counter",
        "description": "New puzzles left on legacy Revisions API tracking because activation failed",
    },
    "sheet_tracking_template_copies_total": {
        "type": "counter",
        "description": "New puzzle sheets copied from the tracked template (no Apps Script API call needed)",
    },
}


def run(conn):
    cursor = conn.cursor()
    parts = []

    inserted = []
    for key, value in NEW_KEYS.items():
        cursor.execute("SELECT `key` FROM config WHERE `key` = %s", (key,))
        if not cursor.fetchone():
            cursor.execute(
                "INSERT INTO config (`key`, val) VALUES (%s, %s)", (key, value)
            )
            inserted.append(key)
    if inserted:
        parts.append(f"added config keys: {', '.join(inserted)}")

    cursor.execute("SELECT val FROM config WHERE `key` = 'METRICS_METADATA'")
    row = cursor.fetchone()
    if row and row["val"]:
        try:
            metadata = json.loads(row["val"])
        except Exception as e:
            conn.commit()
            return False, "; ".join(
                parts + [f"METRICS_METADATA is not valid JSON: {e}"]
            )
        added = [k for k in NEW_METRICS if k not in metadata]
        for k in added:
            metadata[k] = NEW_METRICS[k]
        if added:
            cursor.execute(
                "UPDATE config SET val = %s WHERE `key` = 'METRICS_METADATA'",
                (json.dumps(metadata),),
            )
            parts.append(f"added metrics metadata: {', '.join(added)}")
    else:
        parts.append("METRICS_METADATA row not found; metrics metadata skipped")

    conn.commit()
    if not parts:
        return True, "Sheet template config and metrics already present, nothing to do"
    return True, "; ".join(parts)
