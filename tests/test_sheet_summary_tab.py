#!/usr/bin/env python3
"""Summary tab and the 1000-row Work tab on new puzzle sheets.

New sheets are laid out Metadata, Summary, Work, (hidden _pb_activity), and
Work is at least 1000 x 26. A new file can come from four places (a blank
spreadsheet, the current tracked template, a tracked template built before
the Summary tab existed, a SHEETS_TEMPLATE_ID copy), so creation reads the
file's tabs and adds or adjusts what is missing.

Google is never called: the Drive/Sheets/Script clients are MagicMocks, and
`_apply` below plays the tab-order part of batchUpdate the way Google does.

Run with: pytest tests/test_sheet_summary_tab.py -v
"""

import os
import re
from unittest.mock import MagicMock, patch

import pytest


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PUZZLE = {"name": "Some Puzzle", "roundname": "Round", "puzzle_uri": "https://x/p", "chat_uri": "https://d/c"}

SUMMARY_LABELS = ["Where we are", "What we've tried", "Stuck on / what we need", "Next steps"]


class _Log:
    def __init__(self):
        self.lines = []

    def __call__(self, sev, msg):
        self.lines.append((sev, msg))

    def text(self):
        return "\n".join(m for _, m in self.lines)


def _tab(sheet_id, title, index, rows=None, cols=None, **extra):
    """One entry of a spreadsheets.get response, with Google's habit of
    leaving out zero-valued fields (sheetId 0, index 0)."""
    props = {"title": title}
    if sheet_id:
        props["sheetId"] = sheet_id
    if index:
        props["index"] = index
    if rows is not None:
        props["gridProperties"] = {"rowCount": rows, "columnCount": cols}
    props.update(extra)
    return {"properties": props}


BLANK = [_tab(0, "Sheet1", 0, 1000, 26)]
OLD_TEMPLATE = [
    _tab(1, "Metadata", 0, 7, 2),
    _tab(0, "Work", 1, 100, 26),
    _tab(2, "_pb_activity", 2, 1000, 26),
]
CURRENT_TEMPLATE = [
    _tab(1, "Metadata", 0, 7, 2),
    _tab(3, "Summary", 1, 20, 2),
    _tab(0, "Work", 2, 1000, 26),
    _tab(2, "_pb_activity", 3, 1000, 26),
]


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
    service.files.return_value.create.return_value.execute.return_value = {"id": "blank-id"}
    service.files.return_value.copy.return_value.execute.return_value = {"id": "copy-id"}
    sheets = MagicMock()
    script = MagicMock()
    with patch.object(mod, "configstruct", cfg), \
         patch.object(mod, "debug_log", log), \
         patch.object(mod, "service", service), \
         patch.object(mod, "sheetsservice", sheets), \
         patch.object(mod, "_rate_limiter", MagicMock()), \
         patch.object(mod, "initdrive", lambda: 0), \
         patch.object(mod, "_get_script_service", lambda label: script), \
         patch.object(mod, "_get_thread_http", lambda: None), \
         patch.object(mod.time, "sleep", lambda s: None):
        g = type("G", (), dict(mod=mod, cfg=cfg, log=log, service=service, sheets=sheets, script=script))

        def has_tabs(tabs):
            sheets.spreadsheets.return_value.get.return_value.execute.return_value = {"sheets": tabs}
        g.has_tabs = staticmethod(has_tabs)
        yield g


def _requests(gl):
    return gl.sheets.spreadsheets.return_value.batchUpdate.call_args_list[0].kwargs["body"]["requests"]


def _apply(tabs, requests):
    """Play addSheet / updateSheetProperties against a tab list and return
    the resulting tabs, in order, as {sheetId, title, rows, cols}.

    Follows the Sheets API: addSheet inserts at `index` and refuses an id or
    title that exists; updateSheetProperties reads `index` in before-the-move
    positions (index == current or current + 1 leaves the tab where it is)
    and changes only what `fields` names.
    """
    order = []
    for tab in tabs:
        props = tab["properties"]
        grid = props.get("gridProperties", {})
        order.append({"sheetId": props.get("sheetId", 0), "title": props["title"],
                      "rows": grid.get("rowCount"), "cols": grid.get("columnCount")})
    for request in requests:
        kind, body = next(iter(request.items()))
        if kind == "addSheet":
            props = body["properties"]
            assert props["sheetId"] not in [t["sheetId"] for t in order], "addSheet with an id that exists"
            assert props["title"] not in [t["title"] for t in order], "addSheet with a title that exists"
            grid = props.get("gridProperties", {})
            order.insert(props["index"], {"sheetId": props["sheetId"], "title": props["title"],
                                          "rows": grid.get("rowCount"), "cols": grid.get("columnCount")})
        elif kind == "updateSheetProperties":
            props = body["properties"]
            fields = body["fields"].split(",")
            tab = next(t for t in order if t["sheetId"] == props["sheetId"])
            if "title" in fields:
                tab["title"] = props["title"]
            if "gridProperties.rowCount" in fields:
                tab["rows"] = props["gridProperties"]["rowCount"]
            if "gridProperties.columnCount" in fields:
                tab["cols"] = props["gridProperties"]["columnCount"]
            if "index" in fields:
                current = order.index(tab)
                target = props["index"]
                if target not in (current, current + 1):
                    order.remove(tab)
                    order.insert(target if target < current else target - 1, tab)
            else:
                assert "index" not in props, "index sent but not in the field mask"
        else:
            sheet_id = body.get("range", {}).get("sheetId")
            assert sheet_id in [t["sheetId"] for t in order], f"{kind} addresses a tab that is not there yet"
    return order


def _titles(order):
    return [t["title"] for t in order]


def _by_title(order, title):
    return next(t for t in order if t["title"] == title)


def _cells(requests, sheet_id):
    """Rows of string values written to a tab by updateCells."""
    for request in requests:
        body = request.get("updateCells")
        if body and body["range"]["sheetId"] == sheet_id:
            return [[v.get("userEnteredValue", {}).get("stringValue") for v in row["values"]]
                    for row in body["rows"]]
    return None


def _assert_summary_content(requests, sheet_id):
    cells = _cells(requests, sheet_id)
    assert cells[0] == ["Summary — keep this current"]
    assert [row[0] for row in cells[1:]] == SUMMARY_LABELS
    assert all(row[1] is None for row in cells[1:]), "column B is left empty to write in"

    body = next(r["updateCells"] for r in requests
                if "updateCells" in r and r["updateCells"]["range"]["sheetId"] == sheet_id)
    assert "userEnteredFormat" in body["fields"], "the mask must include the format or bold is dropped"
    assert body["rows"][0]["values"][0]["userEnteredFormat"]["textFormat"]["bold"] is True
    for row in body["rows"][1:]:
        label, space = row["values"]
        assert label["userEnteredFormat"]["textFormat"]["bold"] is True
        assert space["userEnteredFormat"]["wrapStrategy"] == "WRAP"
        # No colours: the Metadata tab uses none either.
        assert "backgroundColor" not in label["userEnteredFormat"]
        assert "backgroundColor" not in space["userEnteredFormat"]

    widths = {r["updateDimensionProperties"]["range"]["startIndex"]: r["updateDimensionProperties"]["properties"]["pixelSize"]
              for r in requests
              if "updateDimensionProperties" in r
              and r["updateDimensionProperties"]["range"]["sheetId"] == sheet_id
              and r["updateDimensionProperties"]["range"]["dimension"] == "COLUMNS"}
    assert widths[1] > widths[0] >= 150, "column B is the wide one"


# ── Blank spreadsheet (no template configured) ─────────────────────────

def test_blank_sheet_gets_metadata_summary_work(gl):
    gl.has_tabs(BLANK)
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == ("blank-id", False)

    requests = _requests(gl)
    order = _apply(BLANK, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work"]
    assert _by_title(order, "Metadata")["sheetId"] == 1, "drive_uri ends #gid=1"
    assert _by_title(order, "Summary")["sheetId"] == 3
    work = _by_title(order, "Work")
    assert (work["sheetId"], work["rows"], work["cols"]) == (0, 1000, 26)
    _assert_summary_content(requests, 3)

    # The default tab of a blank spreadsheet already has id 0: it is renamed,
    # not added a second time.
    added = [r["addSheet"]["properties"]["title"] for r in requests if "addSheet" in r]
    assert added == ["Metadata", "Summary"]


def test_metadata_tab_setup_still_addresses_sheet_1(gl):
    gl.has_tabs(BLANK)
    gl.mod.create_puzzle_sheet("folder", PUZZLE)
    cells = _cells(_requests(gl), 1)
    assert [row[0] for row in cells[:4]] == ["Round Name:", "Puzzle Name:", "Puzzle URL:", "Discord Channel:"]
    assert len(cells) == 7
    assert any("Summary tab" in (row[0] or "") for row in cells), "Metadata points people at the Summary tab"


# ── Tracked template: builder ──────────────────────────────────────────

def test_template_builder_creates_summary_and_big_work_tab(gl):
    gl.sheets.spreadsheets.return_value.create.return_value.execute.return_value = {"spreadsheetId": "new-tpl"}
    gl.script.projects.return_value.create.return_value.execute.return_value = {"scriptId": "new-script"}

    result = gl.mod.build_sheet_template()

    assert result["status"] == "activated"
    body = gl.sheets.spreadsheets.return_value.create.call_args.kwargs["body"]
    tabs = sorted((s["properties"] for s in body["sheets"]), key=lambda p: p["index"])
    assert [(p["title"], p["sheetId"], p["index"]) for p in tabs] == [
        ("Metadata", 1, 0), ("Summary", 3, 1), ("Work", 0, 2), ("_pb_activity", 2, 3),
    ]
    work = tabs[2]["gridProperties"]
    assert (work["rowCount"], work["columnCount"], work["frozenRowCount"]) == (1000, 26, 1)
    assert tabs[3]["hidden"] is True
    assert "hidden" not in tabs[1]

    batches = [c.kwargs for c in gl.sheets.spreadsheets.return_value.batchUpdate.call_args_list]
    assert all(b["spreadsheetId"] == "new-tpl" for b in batches)
    summary_batch = next(b["body"]["requests"] for b in batches
                         if any("updateCells" in r for r in b["body"]["requests"]))
    _assert_summary_content(summary_batch, 3)
    # _pb_activity is still headed and protected as before.
    headers = gl.sheets.spreadsheets.return_value.values.return_value.update.call_args.kwargs
    assert headers["body"] == {"values": [["editor", "timestamp", "num_sheets"]]}
    protected = [r["addProtectedRange"]["protectedRange"]["range"] for b in batches
                 for r in b["body"]["requests"] if "addProtectedRange" in r]
    assert protected == [{"sheetId": 2}]


def test_template_builder_trashes_template_if_summary_setup_fails(gl):
    gl.sheets.spreadsheets.return_value.create.return_value.execute.return_value = {"spreadsheetId": "new-tpl"}
    gl.sheets.spreadsheets.return_value.batchUpdate.return_value.execute.side_effect = Exception("500 backend error")

    result = gl.mod.build_sheet_template()

    assert result["status"] == "failed"
    assert result["template_id"] is None
    assert gl.service.files.return_value.update.call_args.kwargs == {"fileId": "new-tpl", "body": {"trashed": True}}


# ── Tracked template: copies ───────────────────────────────────────────

def test_copy_of_current_template_is_left_as_built(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.has_tabs(CURRENT_TEMPLATE)
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == ("copy-id", True)

    requests = _requests(gl)
    assert not [r for r in requests if "addSheet" in r]
    assert _cells(requests, 3) is None, "an existing Summary tab is not rewritten"
    order = _apply(CURRENT_TEMPLATE, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work", "_pb_activity"]
    assert _by_title(order, "Work")["rows"] == 1000
    # Nothing is moved.
    assert not [r for r in requests if "index" in r.get("updateSheetProperties", {}).get("fields", "")]


def test_copy_of_old_template_gets_summary_added_and_work_grown(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.has_tabs(OLD_TEMPLATE)
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == ("copy-id", True)

    read = gl.sheets.spreadsheets.return_value.get.call_args.kwargs
    assert read["spreadsheetId"] == "copy-id"

    requests = _requests(gl)
    order = _apply(OLD_TEMPLATE, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work", "_pb_activity"]
    assert _by_title(order, "Summary")["sheetId"] == 3
    work = _by_title(order, "Work")
    assert (work["sheetId"], work["rows"], work["cols"]) == (0, 1000, 26)
    _assert_summary_content(requests, 3)

    # One read and still one batchUpdate: the fix-up rides along with the
    # per-puzzle setup.
    assert gl.sheets.spreadsheets.return_value.get.call_count == 1
    assert gl.sheets.spreadsheets.return_value.batchUpdate.call_count == 1

    # _pb_activity: not touched by the batch, and cleared below its header as before.
    activity = _by_title(order, "_pb_activity")
    assert (activity["sheetId"], activity["rows"]) == (2, 1000)
    for request in requests:
        body = next(iter(request.values()))
        assert body.get("properties", {}).get("sheetId") != 2
        assert body.get("range", {}).get("sheetId") != 2
    clear = gl.sheets.spreadsheets.return_value.values.return_value.clear.call_args.kwargs
    assert clear == {"spreadsheetId": "copy-id", "range": "_pb_activity!A2:C", "body": {}}


def test_work_tab_bigger_than_the_minimum_is_not_shrunk(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    tabs = [_tab(1, "Metadata", 0, 7, 2), _tab(0, "Work", 1, 2500, 40), _tab(2, "_pb_activity", 2, 1000, 26)]
    gl.has_tabs(tabs)
    gl.mod.create_puzzle_sheet("folder", PUZZLE)
    work = _by_title(_apply(tabs, _requests(gl)), "Work")
    assert (work["rows"], work["cols"]) == (2500, 40)


def test_narrow_work_tab_is_widened_to_26_columns(gl):
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    tabs = [_tab(1, "Metadata", 0, 7, 2), _tab(0, "Work", 1, 100, 10)]
    gl.has_tabs(tabs)
    gl.mod.create_puzzle_sheet("folder", PUZZLE)
    work = _by_title(_apply(tabs, _requests(gl)), "Work")
    assert (work["rows"], work["cols"]) == (1000, 26)


# ── Legacy SHEETS_TEMPLATE_ID copies ───────────────────────────────────

def test_legacy_template_copy_gets_summary_and_big_work_tab(gl):
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    # A hand-made template: the working tab first, Metadata second.
    tabs = [_tab(0, "Sheet1", 0, 100, 26), _tab(1, "Metadata", 1, 7, 2)]
    gl.has_tabs(tabs)
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == ("copy-id", False)

    requests = _requests(gl)
    order = _apply(tabs, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work"]
    assert _by_title(order, "Work")["rows"] == 1000
    _assert_summary_content(requests, 3)
    gl.sheets.spreadsheets.return_value.values.return_value.clear.assert_not_called()


def test_legacy_template_with_its_own_summary_tab_keeps_it(gl):
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    tabs = [_tab(1, "Metadata", 0, 7, 2), _tab(0, "Work", 1, 100, 26), _tab(77, "Summary", 2, 50, 5)]
    gl.has_tabs(tabs)
    gl.mod.create_puzzle_sheet("folder", PUZZLE)

    requests = _requests(gl)
    order = _apply(tabs, requests)     # _apply fails on a second "Summary"
    assert _titles(order) == ["Metadata", "Summary", "Work"]
    summary = _by_title(order, "Summary")
    assert (summary["sheetId"], summary["rows"], summary["cols"]) == (77, 50, 5)
    assert _cells(requests, 77) is None


def test_summary_takes_a_free_id_when_3_is_in_use(gl):
    gl.cfg["SHEETS_TEMPLATE_ID"] = "legacy-id"
    tabs = [_tab(1, "Metadata", 0, 7, 2), _tab(0, "Work", 1, 100, 26), _tab(3, "Grid", 2, 100, 26)]
    gl.has_tabs(tabs)
    gl.mod.create_puzzle_sheet("folder", PUZZLE)

    requests = _requests(gl)
    order = _apply(tabs, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work", "Grid"]
    summary_id = _by_title(order, "Summary")["sheetId"]
    assert summary_id not in (0, 1, 3)
    _assert_summary_content(requests, summary_id)


# ── The tab read fails ─────────────────────────────────────────────────

def test_unreadable_copy_still_gets_set_up_without_a_summary_tab(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.sheets.spreadsheets.return_value.get.return_value.execute.side_effect = Exception("500 backend error")
    assert gl.mod.create_puzzle_sheet_with_tracking("folder", PUZZLE) == ("copy-id", True)

    requests = _requests(gl)
    # Adding a Summary tab to a copy that may already have one would fail the
    # whole batch, so it is left alone; Work is still grown.
    assert not [r for r in requests if "addSheet" in r]
    work = next(r["updateSheetProperties"] for r in requests
                if r.get("updateSheetProperties", {}).get("properties", {}).get("sheetId") == 0)
    assert work["properties"]["gridProperties"]["rowCount"] == 1000
    assert "gridProperties.rowCount" in work["fields"]
    assert "index" not in work["fields"]
    assert "Could not read the new sheet's tabs" in gl.log.text()


def test_unreadable_blank_sheet_is_assumed_to_have_the_default_tab(gl):
    gl.sheets.spreadsheets.return_value.get.return_value.execute.side_effect = Exception("500 backend error")
    assert gl.mod.create_puzzle_sheet("folder", PUZZLE) == "blank-id"
    requests = _requests(gl)
    order = _apply(BLANK, requests)
    assert _titles(order) == ["Metadata", "Summary", "Work"]
    _assert_summary_content(requests, 3)


def test_rate_limited_tab_read_is_retried(gl):
    gl.cfg["PUZZLE_SHEET_TEMPLATE_ID"] = "tpl-id"
    gl.sheets.spreadsheets.return_value.get.return_value.execute.side_effect = [
        Exception("429 RATE_LIMIT_EXCEEDED"), {"sheets": OLD_TEMPLATE},
    ]
    gl.mod.create_puzzle_sheet("folder", PUZZLE)
    assert _titles(_apply(OLD_TEMPLATE, _requests(gl))) == ["Metadata", "Summary", "Work", "_pb_activity"]


# ── Sheet count: Summary is not a tab a solver added ───────────────────

def _on_edit(source):
    """The text of onEdit() in an Apps Script source."""
    start = source.index("function onEdit(e)")
    following = re.search(r"\n(?:async )?function \w+\(", source[start + 1:])
    return source[start:start + 1 + following.start()] if following else source[start:]


def _addon_sources(mod):
    with open(os.path.join(REPO_ROOT, "scripts", "puzzle_tools_addon_latest.gs")) as f:
        return {"built-in tracker": mod._APPS_SCRIPT_ONEDIT_CODE, "puzzle_tools_addon_latest.gs": f.read()}


def test_addon_does_not_count_the_summary_tab(gl):
    for name, source in _addon_sources(gl.mod).items():
        assert re.search(r"SUMMARY_SHEET_NAME = 'Summary';", source), name
        on_edit = _on_edit(source)
        count = on_edit.index("ss.getSheets().length - 1")
        skip = on_edit.index("if (ss.getSheetByName(SUMMARY_SHEET_NAME))")
        write = on_edit.index("setValue(numSheets)")
        assert count < skip < write, name
        assert "numSheets -= 1" in on_edit[skip:write], name


def test_addon_tracks_edits_on_every_tab_including_summary(gl):
    """onEdit records the editor whichever tab was edited: it never looks at
    the edited range or the active sheet, so nothing can leave Summary out."""
    for name, source in _addon_sources(gl.mod).items():
        on_edit = _on_edit(source)
        for probe in ("e.range", "e.source", "getActiveSheet", "getActiveRange", "getSheetName"):
            assert probe not in on_edit, f"{name}: onEdit looks at {probe}"


def test_num_sheets_from_the_activity_tab_is_passed_through_unchanged(gl):
    gl.sheets.spreadsheets.return_value.values.return_value.get.return_value.execute.return_value = {
        "values": [["editor", "timestamp", "num_sheets"], ["a@example.org", "1700000000", "2"]],
    }
    info = gl.mod.get_puzzle_sheet_info_activity("fileid", "P")
    assert info["sheetcount"] == 2
    read = gl.sheets.spreadsheets.return_value.values.return_value.get.call_args.kwargs
    assert read["range"] == "_pb_activity!A:C"


def test_revisions_path_does_not_count_the_summary_tab(gl):
    gl.service.revisions.return_value.list.return_value.execute.return_value = {"revisions": []}

    gl.has_tabs([_tab(1, "Metadata", 0), _tab(0, "Work", 1)])
    before = gl.mod.get_puzzle_sheet_info_legacy("fileid", "P")["sheetcount"]

    gl.has_tabs([_tab(1, "Metadata", 0), _tab(3, "Summary", 1), _tab(0, "Work", 2)])
    after = gl.mod.get_puzzle_sheet_info_legacy("fileid", "P")["sheetcount"]

    assert (before, after) == (2, 2)

    gl.has_tabs([_tab(1, "Metadata", 0), _tab(3, "Summary", 1), _tab(0, "Work", 2), _tab(9, "Grid", 3)])
    assert gl.mod.get_puzzle_sheet_info_legacy("fileid", "P")["sheetcount"] == 3
