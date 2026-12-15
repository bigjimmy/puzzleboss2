#!/usr/bin/env python3
"""A puzzle has at most one open hint request.

Two requests for one puzzle within seconds of each other were both queued
during the agent-run hunt exercise; people can do the same from the board.

Run with: pytest tests/test_hint_duplicates.py -v
"""

from unittest.mock import MagicMock, patch


def _db(existing):
    """puzzle lookup -> found; open-hint lookup -> `existing`; next position -> 1."""
    db = MagicMock()
    cur = db.connection.cursor.return_value
    cur.fetchone.side_effect = [{"id": 3}, existing, {"next_pos": 1}]
    cur.lastrowid = 42
    return db, cur


def _post(client, text="stuck"):
    return client.post(
        "/hints", json={"puzzle_id": 3, "solver": "someone", "request_text": text}
    )


def test_a_second_open_hint_for_a_puzzle_is_refused(pbrest, client):
    db, cur = _db({"id": 7})
    with patch.object(pbrest, "mysql", db):
        resp = _post(client)
    assert resp.status_code == 409
    body = resp.get_json()
    assert body["existing_hint"] == 7 and "already has a hint request" in body["error"]
    assert not any("INSERT INTO hint" in c[0][0] for c in cur.execute.call_args_list)


def test_the_first_hint_is_queued(pbrest, client):
    db, cur = _db(None)
    with (
        patch.object(pbrest, "mysql", db),
        patch.object(pbrest, "invalidate_cache_with_stats", lambda: None),
    ):
        resp = _post(client)
    assert resp.status_code == 200 and resp.get_json()["hint"]["id"] == 42
    assert any("INSERT INTO hint" in c[0][0] for c in cur.execute.call_args_list)


def test_only_open_hints_block_and_the_puzzle_row_is_locked(pbrest, client):
    db, cur = _db(None)
    with (
        patch.object(pbrest, "mysql", db),
        patch.object(pbrest, "invalidate_cache_with_stats", lambda: None),
    ):
        _post(client)
    sql = [c[0][0] for c in cur.execute.call_args_list]
    assert any("FROM puzzle WHERE id = %s FOR UPDATE" in q for q in sql)
    check = [q for q in sql if "FROM hint WHERE puzzle_id" in q][0]
    assert "'queued','ready','submitted'" in check and "answered" not in check
