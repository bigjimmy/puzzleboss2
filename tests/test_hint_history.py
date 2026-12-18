#!/usr/bin/env python3
"""GET /hints?history=1 adds the answered hints; without it nothing changes.

Run with: pytest tests/test_hint_history.py -v
"""

import datetime
from unittest.mock import MagicMock, patch


def _row(id, status, answered=None):
    return {
        "id": id,
        "puzzle_id": 3,
        "puzzle_name": "BLASTfromthePast",
        "solver": "someone",
        "queue_position": 0 if status == "answered" else 1,
        "request_text": "stuck on extraction",
        "status": status,
        "created_at": datetime.datetime(2027, 1, 16, 14, 0, 0),
        "answered_at": answered,
        "submitted_at": None,
    }


def _db(active, answered):
    """A cursor that answers the active query and then the history query."""
    db = MagicMock()
    cur = db.connection.cursor.return_value
    cur.fetchall.side_effect = [active, answered]
    return db, cur


def test_default_response_is_unchanged(pbrest, client):
    db, cur = _db([_row(7, "ready")], [])
    with patch.object(pbrest, "mysql", db):
        body = client.get("/hints").get_json()
    assert set(body) == {"status", "hints"} and [h["id"] for h in body["hints"]] == [7]
    ran = [c[0][0] for c in cur.execute.call_args_list]
    assert not any(
        "status = 'answered'" in q for q in ran
    ), "the history query must not run unless asked for"


def test_history_adds_answered_hints(pbrest, client):
    when = datetime.datetime(2027, 1, 16, 15, 30, 0)
    db, cur = _db(
        [_row(7, "ready")], [_row(5, "answered", when), _row(2, "answered", when)]
    )
    with patch.object(pbrest, "mysql", db):
        body = client.get("/hints?history=1").get_json()
    assert [h["id"] for h in body["hints"]] == [7]
    assert [h["id"] for h in body["answered"]] == [5, 2]
    assert body["answered"][0]["answered_at"] == "2027-01-16T15:30:00Z"
    history_sql = cur.execute.call_args_list[-1][0][0]
    assert (
        "status = 'answered'" in history_sql
        and "ORDER BY h.answered_at DESC" in history_sql
        and "LIMIT 200" in history_sql
    )


def test_history_is_empty_list_when_nothing_answered(pbrest, client):
    db, _ = _db([], [])
    with patch.object(pbrest, "mysql", db):
        body = client.get("/hints?history=1").get_json()
    assert body["hints"] == [] and body["answered"] == []


def test_the_proxy_forwards_only_the_history_flag():
    import os

    proxy = open(
        os.path.join(os.path.dirname(__file__), "..", "www", "apicall.php")
    ).read()
    case = proxy[
        proxy.index('    case "hints":\n      // history=1') : proxy.index(
            '    case "hintcount":'
        )
    ]
    assert (
        "=== '1') ? '?history=1' : ''" in case
    )  # a fixed string, never the caller's own value
