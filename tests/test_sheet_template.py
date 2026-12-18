#!/usr/bin/env python3
"""Tracked sheet template, Apps Script activation outcomes, step 4, activate_all.

Background (December 2026 load exercise): Google refuses Apps Script
projects.create after about 25 creations an hour by one impersonated user
(429 RESOURCE_EXHAUSTED). Every sheet created after that was left without
the tracker, forever. Copying a spreadsheet that already has the bound
tracker is not throttled, so new sheets are now copied from a tracked
template (PUZZLE_SHEET_TEMPLATE_ID) when one is configured.

Google is never called: the Drive/Sheets/Script clients are MagicMocks.

Run with: pytest tests/test_sheet_template.py -v
"""

from unittest.mock import MagicMock, patch

import pytest

RATE_LIMIT_TEXT = (
    "<HttpError 429 when requesting https://script.googleapis.com/v1/projects?alt=json "
    'returned "Resource has been exhausted (e.g. check quota).". Details: "RESOURCE_EXHAUSTED">'
)


class _Log:
    def __init__(self):
        self.lines = []

    def __call__(self, sev, msg):
        self.lines.append((sev, msg))

    def text(self):
        return "\n".join(m for _, m in self.lines)


@pytest.fixture
def gl(pbrest):
    """pbgooglelib as pbrest sees it, with every Google client mocked."""
    mod = pbrest.pbgooglelib
    log = _Log()
    cfg = {
        "SKIP_GOOGLE_API": "false",
        "SHEETS_TEMPLATE_ID": "none",
        "DOMAINNAME": "example.org",
        "BIGJIMMY_QUOTAFAIL_MAX_RETRIES": "3",
        "BIGJIMMY_QUOTAFAIL_DELAY": "5",
    }
    service = MagicMock()
    service.files.return_value.create.return_value.execute.return_value = {
        "id": "blank-id"
    }
    service.files.return_value.copy.return_value.execute.return_value = {
        "id": "copy-id"
    }
    sheets = MagicMock()
    script = MagicMock()
    sleeps = []
    with (
        patch.object(mod, "configstruct", cfg),
        patch.object(mod, "debug_log", log),
        patch.object(mod, "service", service),
        patch.object(mod, "sheetsservice", sheets),
        patch.object(mod, "_rate_limiter", MagicMock()),
        patch.object(mod, "initdrive", lambda: 0),
        patch.object(mod, "_get_script_service", lambda label: script),
        patch.object(mod.time, "sleep", lambda s: sleeps.append(s)),
    ):
        yield type(
            "G",
            (),
            dict(
                mod=mod,
                cfg=cfg,
                log=log,
                service=service,
                sheets=sheets,
                script=script,
                sleeps=sleeps,
            ),
        )


PUZZLE = {
    "name": "Some Puzzle",
    "roundname": "Round",
    "puzzle_uri": "https://x/p",
    "chat_uri": "https://d/c",
}


def _batch_requests(sheets):
    body = sheets.spreadsheets.return_value.batchUpdate.call_args_list[0].kwargs["body"]
    return body["requests"]


# ── create_puzzle_sheet: template copy vs. unchanged legacy paths ──────


def test_template_set_copies_template_and_clears_activity_rows(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    sheet_id, tracked = gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE)

    assert (sheet_id, tracked) == ("copy-id", True)
    copy_kwargs = gl.service.files.return_value.copy.call_args.kwargs
    assert copy_kwargs["fileId"] == "tpl-id"
    assert copy_kwargs["body"]["name"] == "Some Puzzle"
    assert copy_kwargs["body"]["parents"] == ["folder"]
    gl.service.files.return_value.create.assert_not_called()

    # Copy path: existing tabs are relabelled, none added.
    kinds = [next(iter(r)) for r in _batch_requests(gl.sheets)]
    assert "addSheet" not in kinds
    assert kinds.count("updateSheetProperties") == 2

    # Domain permission as before.
    perm = gl.service.permissions.return_value.create.call_args.kwargs
    assert perm["fileId"] == "copy-id"
    assert perm["body"]["domain"] == "example.org"

    # _pb_activity emptied below the header.
    clear = (
        gl.sheets.spreadsheets.return_value.values.return_value.clear.call_args.kwargs
    )
    assert clear["spreadsheetId"] == "copy-id"
    assert clear["range"] == "_pb_activity!A2:C"


def test_template_takes_precedence_over_sheets_template_id(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    _, tracked = gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE)
    assert tracked is True
    assert gl.service.files.return_value.copy.call_args.kwargs["fileId"] == "tpl-id"


@pytest.mark.parametrize("unset", [None, "", "none", "  "])
def test_unset_key_blank_sheet_path_unchanged(gl, unset):
    if unset is not None:
        gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = unset
    assert gl.mod.create_puzzle_sheet("folder", PUZZLE) == "blank-id"
    gl.service.files.return_value.copy.assert_not_called()
    kinds = [next(iter(r)) for r in _batch_requests(gl.sheets)]
    assert kinds.count("addSheet") == 2
    gl.sheets.spreadsheets.return_value.values.return_value.clear.assert_not_called()


def test_unset_key_legacy_template_copy_unchanged(gl):
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    sheet_id, tracked = gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE)
    assert (sheet_id, tracked) == ("copy-id", False)
    assert gl.service.files.return_value.copy.call_args.kwargs["fileId"] == "legacy-id"
    gl.sheets.spreadsheets.return_value.values.return_value.clear.assert_not_called()


def test_unreadable_template_falls_back_instead_of_exiting(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "gone-id"
    gl.service.files.return_value.copy.return_value.execute.side_effect = Exception(
        "404 File not found: gone-id"
    )
    sheet_id, tracked = gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE)
    assert (sheet_id, tracked) == ("blank-id", False)
    assert "Could not copy tracked sheet template gone-id" in gl.log.text()


def test_failed_clear_is_not_fatal(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.sheets.spreadsheets.return_value.values.return_value.clear.return_value.execute.side_effect = Exception(
        "400 Unable to parse range"
    )
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == (
        "copy-id",
        True,
    )
    assert "Could not clear copied _pb_activity rows" in gl.log.text()


# ── try_activate_puzzle_sheet outcomes ─────────────────────────────────


def test_activation_success(gl):
    gl.script.projects.return_value.create.return_value.execute.return_value = {
        "scriptId": "s1"
    }
    gl.sheets.spreadsheets.return_value.batchUpdate.return_value.execute.return_value = {
        "replies": [{"addSheet": {"properties": {"sheetId": 7}}}]
    }
    result = gl.mod.try_activate_puzzle_sheet("sheet", "P")
    assert result == {"status": "activated", "error": None, "rate_limited_hits": 0}
    assert gl.mod.activate_puzzle_sheet_via_api("sheet", "P") is True


def test_activation_429_is_rate_limited_and_logs_google_text(gl):
    gl.script.projects.return_value.create.return_value.execute.side_effect = Exception(
        RATE_LIMIT_TEXT
    )
    before = gl.mod.get_quota_failure_count()

    result = gl.mod.try_activate_puzzle_sheet("sheet", "P")

    assert result["status"] == "rate_limited"
    assert result["rate_limited_hits"] == 3  # BIGJIMMY_QUOTAFAIL_MAX_RETRIES
    assert "RESOURCE_EXHAUSTED" in result["error"]
    assert gl.mod.get_quota_failure_count() - before == 3
    assert len(gl.sleeps) == 2, "no sleep after the last attempt"
    give_up = [
        (s, m) for s, m in gl.log.lines if "EXHAUSTED retries creating script" in m
    ]
    assert give_up and give_up[0][0] == 1
    assert (
        "Resource has been exhausted" in give_up[0][1]
    ), "give-up line must carry Google's error"
    per_attempt = [m for s, m in gl.log.lines if "Rate limit creating script" in m]
    assert len(per_attempt) == 3 and all("RESOURCE_EXHAUSTED" in m for m in per_attempt)
    gl.script.projects.return_value.updateContent.assert_not_called()
    assert gl.mod.activate_puzzle_sheet_via_api("sheet", "P") is False


def test_activation_max_retries_override_single_attempt(gl):
    gl.script.projects.return_value.create.return_value.execute.side_effect = Exception(
        RATE_LIMIT_TEXT
    )
    result = gl.mod.try_activate_puzzle_sheet("sheet", "P", max_retries=1)
    assert result["status"] == "rate_limited"
    assert result["rate_limited_hits"] == 1
    assert gl.sleeps == []


def test_activation_other_error_is_failed(gl):
    gl.script.projects.return_value.create.return_value.execute.side_effect = Exception(
        "403 PERMISSION_DENIED"
    )
    result = gl.mod.try_activate_puzzle_sheet("sheet", "P")
    assert result["status"] == "failed"
    assert "PERMISSION_DENIED" in result["error"]
    assert result["rate_limited_hits"] == 0


def test_activation_skipped_when_google_disabled(gl):
    gl.cfg["SKIP_GOOGLE_API"] = "true"
    assert gl.mod.try_activate_puzzle_sheet("sheet", "P")["status"] == "skipped"


# ── Building / refreshing the template ─────────────────────────────────


def test_build_template_layout_and_script(gl):
    gl.sheets.spreadsheets.return_value.create.return_value.execute.return_value = {
        "spreadsheetId": "new-tpl"
    }
    gl.script.projects.return_value.create.return_value.execute.return_value = {
        "scriptId": "new-script"
    }

    result = gl.mod.build_sheet_template()

    assert result["status"] == "activated"
    assert (result["template_id"], result["script_id"]) == ("new-tpl", "new-script")
    body = gl.sheets.spreadsheets.return_value.create.call_args.kwargs["body"]
    tabs = {s["properties"]["title"]: s["properties"] for s in body["sheets"]}
    # The copy path addresses Work as sheetId 0 and Metadata as sheetId 1.
    assert tabs["Work"]["sheetId"] == 0
    assert tabs["Metadata"]["sheetId"] == 1
    assert tabs["_pb_activity"]["hidden"] is True
    headers = (
        gl.sheets.spreadsheets.return_value.values.return_value.update.call_args.kwargs
    )
    assert headers["spreadsheetId"] == "new-tpl"
    assert headers["body"] == {"values": [["editor", "timestamp", "num_sheets"]]}
    assert (
        gl.script.projects.return_value.create.call_args.kwargs["body"]["parentId"]
        == "new-tpl"
    )
    gl.script.projects.return_value.updateContent.assert_called_once()


def test_build_template_rate_limited_trashes_half_built_sheet(gl):
    gl.sheets.spreadsheets.return_value.create.return_value.execute.return_value = {
        "spreadsheetId": "new-tpl"
    }
    gl.script.projects.return_value.create.return_value.execute.side_effect = Exception(
        RATE_LIMIT_TEXT
    )

    result = gl.mod.build_sheet_template()

    assert result["status"] == "rate_limited"
    assert result["template_id"] is None
    trash = gl.service.files.return_value.update.call_args.kwargs
    assert trash == {"fileId": "new-tpl", "body": {"trashed": True}}


def test_refresh_template_pushes_content_without_create(gl):
    result = gl.mod.refresh_sheet_template_script("tpl-script")
    assert result["status"] == "activated"
    gl.script.projects.return_value.create.assert_not_called()
    assert (
        gl.script.projects.return_value.updateContent.call_args.kwargs["scriptId"]
        == "tpl-script"
    )


# ── pbrest: creation steps 3 and 4 ─────────────────────────────────────


def _req(**extra):
    row = {
        "name": "Some Puzzle",
        "round_id": 1,
        "puzzle_uri": "https://x/p",
        "ismeta": 0,
        "is_speculative": 0,
        "chat_channel_link": "https://d/c",
        "drive_id": "sheet-1",
        "addon_activated": 0,
    }
    row.update(extra)
    return row


@pytest.fixture
def step_env(pbrest):
    conn = MagicMock()
    cursor = MagicMock()
    stats = []
    log = _Log()
    with (
        patch.object(pbrest, "_cursor", lambda: (conn, cursor)),
        patch.object(
            pbrest, "increment_botstat", lambda name, c, *a: stats.append(name)
        ),
        patch.object(
            pbrest.pblib, "increment_botstat", lambda name, c, *a: stats.append(name)
        ),
        patch.object(pbrest, "debug_log", log),
        patch.dict(pbrest.configstruct, {"SKIP_GOOGLE_API": "false"}),
    ):
        yield type("E", (), dict(conn=conn, cursor=cursor, stats=stats, log=log))


def test_step3_template_copy_marks_addon_activated(pbrest, step_env):
    step_env.cursor.fetchone.return_value = _req(drive_id="")
    with (
        patch.object(
            pbrest,
            "get_round_part",
            lambda rid, part: {"round": {part: "https://drive/folder"}},
        ),
        patch.object(
            pbrest,
            "create_puzzle_sheet_with_tracking",
            lambda folder, d: ("copy-id", True),
        ),
    ):
        out = pbrest._run_creation_step("code", 3)
    assert out["tracked"] is True
    update = [
        c
        for c in step_env.cursor.execute.call_args_list
        if "UPDATE temp_puzzle_creation" in c.args[0]
    ]
    assert update[0].args[1][2] == 1, "addon_activated must be set for a template copy"
    assert "sheet_tracking_template_copies_total" in step_env.stats


def test_step3_untracked_sheet_leaves_addon_unset(pbrest, step_env):
    step_env.cursor.fetchone.return_value = _req(drive_id="")
    with (
        patch.object(
            pbrest,
            "get_round_part",
            lambda rid, part: {"round": {part: "https://drive/folder"}},
        ),
        patch.object(
            pbrest,
            "create_puzzle_sheet_with_tracking",
            lambda folder, d: ("blank-id", False),
        ),
    ):
        out = pbrest._run_creation_step("code", 3)
    assert out["tracked"] is False
    update = [
        c
        for c in step_env.cursor.execute.call_args_list
        if "UPDATE temp_puzzle_creation" in c.args[0]
    ]
    assert update[0].args[1][2] == 0
    assert step_env.stats == []


def test_step4_skips_apps_script_when_already_tracked(pbrest, step_env):
    step_env.cursor.fetchone.return_value = _req(addon_activated=1)
    activate = MagicMock()
    with patch.object(pbrest, "try_activate_puzzle_sheet", activate):
        out = pbrest._run_creation_step("code", 4)
    activate.assert_not_called()
    assert out["addon_activated"] is True
    assert out["from_template"] is True


def test_step4_failure_counts_fallback_and_keeps_alert_text(pbrest, step_env):
    step_env.cursor.fetchone.return_value = _req()
    with patch.object(
        pbrest,
        "try_activate_puzzle_sheet",
        lambda d, n: {
            "status": "rate_limited",
            "error": RATE_LIMIT_TEXT,
            "rate_limited_hits": 10,
        },
    ):
        out = pbrest._run_creation_step("code", 4)
    assert out["addon_activated"] is False
    assert "Sheet tracking activation failed" in step_env.log.text()
    assert "sheet_tracking_fallbacks_total" in step_env.stats
    assert "sheet_tracking_activation_failures_total" in step_env.stats
    assert "sheet_tracking_rate_limited_total" in step_env.stats


def test_step4_success_marks_addon_activated(pbrest, step_env):
    step_env.cursor.fetchone.return_value = _req()
    with patch.object(
        pbrest,
        "try_activate_puzzle_sheet",
        lambda d, n: {"status": "activated", "error": None, "rate_limited_hits": 0},
    ):
        out = pbrest._run_creation_step("code", 4)
    assert out["addon_activated"] is True
    assert "sheet_tracking_activations_total" in step_env.stats


# ── pbrest: activate_all is bounded ────────────────────────────────────


def _puzzles(n):
    return [{"id": i, "name": f"P{i}", "drive_id": f"d{i}"} for i in range(n, 0, -1)]


def test_activate_all_stops_at_time_budget(pbrest, client, step_env):
    step_env.cursor.fetchall.return_value = _puzzles(4)
    now = [0.0]
    calls = []

    def fake_activate(drive_id, name, max_retries=None):
        calls.append((name, max_retries))
        now[0] += 20.0  # each activation "takes" 20 s of a 30 s budget
        return {"status": "activated", "error": None, "rate_limited_hits": 0}

    with (
        patch.object(pbrest, "try_activate_puzzle_sheet", fake_activate),
        patch.object(pbrest, "ACTIVATE_ALL_TIME_BUDGET_SECONDS", 30),
        patch.object(pbrest.time, "monotonic", lambda: now[0]),
    ):
        resp = client.post("/puzzles/activate_all", json={})
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["activated"] == 2 and body["failed"] == 0
    assert body["remaining"] == 2
    assert body["remaining_names"] == ["P2", "P1"]
    assert body["rate_limited"] is False
    assert [c[1] for c in calls] == [pbrest.ACTIVATE_ALL_MAX_RETRIES] * 2
    assert {"name", "status"} <= set(body["results"][0])


def test_activate_all_stops_at_first_429(pbrest, client, step_env):
    step_env.cursor.fetchall.return_value = _puzzles(3)
    outcomes = iter(
        [
            {"status": "activated", "error": None, "rate_limited_hits": 0},
            {
                "status": "rate_limited",
                "error": RATE_LIMIT_TEXT,
                "rate_limited_hits": 2,
            },
        ]
    )
    with patch.object(
        pbrest,
        "try_activate_puzzle_sheet",
        lambda d, n, max_retries=None: next(outcomes),
    ):
        body = client.post("/puzzles/activate_all", json={}).get_json()
    assert (body["activated"], body["failed"], body["remaining"]) == (1, 1, 1)
    assert body["rate_limited"] is True
    assert body["remaining_names"] == ["P1"]
    assert "RESOURCE_EXHAUSTED" in body["results"][1]["error"]


def test_activate_all_nothing_to_do_shape(pbrest, client, step_env):
    step_env.cursor.fetchall.return_value = []
    body = client.post("/puzzles/activate_all", json={}).get_json()
    assert body["activated"] == 0 and body["failed"] == 0 and body["remaining"] == 0


# ── pbrest: POST /google/sheet_template ────────────────────────────────


@pytest.fixture
def tpl_env(pbrest, step_env):
    cfg = {
        "ADMIN_TOKEN_ENFORCE": "true",
        "SKIP_GOOGLE_API": "false",
        "PUZZLE_SHEET_TEMPLATE_ID": "",
        "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID": "",
    }
    with (
        patch.object(pbrest, "internal_token_valid", lambda t: True),
        patch.dict(pbrest.configstruct, cfg),
        patch.dict(pbrest.pbgooglelib.configstruct, cfg),
    ):
        yield step_env


def test_template_endpoint_builds_and_stores_ids(pbrest, client, tpl_env):
    built = {
        "status": "activated",
        "error": None,
        "rate_limited_hits": 0,
        "template_id": "new-tpl",
        "script_id": "new-script",
    }
    with patch.object(pbrest.pbgooglelib, "build_sheet_template", lambda: built):
        resp = client.post("/google/sheet_template", json={})
    body = resp.get_json()
    assert resp.status_code == 200
    assert body["action"] == "built"
    stored = {
        c.args[1][0]: c.args[1][1]
        for c in tpl_env.cursor.execute.call_args_list
        if "INSERT INTO config" in c.args[0]
    }
    assert stored == {
        "PUZZLE_SHEET_TEMPLATE_ID": "new-tpl",
        "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID": "new-script",
    }
    tpl_env.conn.commit.assert_called()


def test_template_endpoint_refreshes_existing_script(pbrest, client, tpl_env):
    pbrest.configstruct.update(
        {"PUZZLE_SHEET_TEMPLATE_ID": "tpl", "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID": "scr"}
    )
    pbrest.pbgooglelib.configstruct.update({"PUZZLE_SHEET_TEMPLATE_ID": "tpl"})
    build = MagicMock()
    with (
        patch.object(
            pbrest.pbgooglelib,
            "refresh_sheet_template_script",
            lambda sid: {"status": "activated", "error": None, "rate_limited_hits": 0},
        ),
        patch.object(pbrest.pbgooglelib, "build_sheet_template", build),
    ):
        body = client.post("/google/sheet_template", json={}).get_json()
    assert body["action"] == "refreshed"
    assert (body["template_id"], body["script_id"]) == ("tpl", "scr")
    build.assert_not_called()


def test_template_endpoint_rebuild_flag_builds_new(pbrest, client, tpl_env):
    pbrest.configstruct.update(
        {"PUZZLE_SHEET_TEMPLATE_ID": "tpl", "PUZZLE_SHEET_TEMPLATE_SCRIPT_ID": "scr"}
    )
    pbrest.pbgooglelib.configstruct.update({"PUZZLE_SHEET_TEMPLATE_ID": "tpl"})
    refresh = MagicMock()
    built = {
        "status": "activated",
        "error": None,
        "rate_limited_hits": 0,
        "template_id": "tpl2",
        "script_id": "scr2",
    }
    with (
        patch.object(pbrest.pbgooglelib, "refresh_sheet_template_script", refresh),
        patch.object(pbrest.pbgooglelib, "build_sheet_template", lambda: built),
    ):
        body = client.post("/google/sheet_template", json={"rebuild": True}).get_json()
    refresh.assert_not_called()
    assert body["action"] == "built"
    assert body["previous_template_id"] == "tpl"


def test_template_endpoint_rate_limited_is_429(pbrest, client, tpl_env):
    failed = {
        "status": "rate_limited",
        "error": RATE_LIMIT_TEXT,
        "rate_limited_hits": 2,
        "template_id": None,
        "script_id": None,
    }
    with patch.object(pbrest.pbgooglelib, "build_sheet_template", lambda: failed):
        resp = client.post("/google/sheet_template", json={})
    assert resp.status_code == 429
    assert "RESOURCE_EXHAUSTED" in resp.get_json()["error"]
    insert = [
        c
        for c in tpl_env.cursor.execute.call_args_list
        if "INSERT INTO config" in c.args[0]
    ]
    assert insert == [], "nothing stored when the build fails"


def test_template_endpoint_google_disabled(pbrest, client, tpl_env):
    pbrest.configstruct["SKIP_GOOGLE_API"] = "true"
    resp = client.post("/google/sheet_template", json={})
    assert resp.status_code == 400
