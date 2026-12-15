#!/usr/bin/env python3
"""Activity rows name the person who made the change.

Status changes and notes used to be logged against the system solver (id
100) whoever made them, so the activity page could not answer "who marked
this Needs eyes?". The PHP tier now sends the authenticated username in
X-Remote-User on every API call and the API records the matching solver id.
The header is recorded, never trusted: no header (puzzcord, bigjimmybot,
scripts) or a name that is not a solver stays with the system solver.

Run with: pytest tests/test_activity_attribution.py -v
"""

import os
import re
from unittest.mock import MagicMock, patch

import pytest

import pblib

SOLVERS = {"alice": 205}
WWW = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "www")


def _puzzle(status="Being worked", answer=None):
    return {
        "status": "ok",
        "puzzle": {
            "id": 3,
            "name": "SneakyFox",
            "status": status,
            "answer": answer,
            "ismeta": 0,
            "round_id": 1,
            "chat_channel_id": "123",
        },
    }


class _FakeDb:
    """A connection whose cursor answers the solver-name lookup and swallows
    everything else. Counts the lookups."""

    def __init__(self, fail_lookup=False):
        self.lookups = []
        self.fail_lookup = fail_lookup

    def cursor(self):
        db = self
        cur = MagicMock()
        state = {"row": None}

        def execute(sql, params=()):
            state["row"] = None
            if "FROM solver WHERE name" in sql:
                db.lookups.append(params[0])
                if db.fail_lookup:
                    raise RuntimeError("database went away")
                sid = SOLVERS.get(params[0])
                state["row"] = {"id": sid} if sid is not None else None

        cur.execute.side_effect = execute
        cur.fetchone.side_effect = lambda: state["row"]
        return cur

    def commit(self):
        pass


@pytest.fixture
def world(pbrest):
    """Post to the real routes with the database faked; collect every
    activity row that would have been written."""

    def run(client, path, body, user=None, puzzle=None, db=None):
        db = db or _FakeDb()
        run.db = db
        fake_mysql = MagicMock()
        fake_mysql.connection = db
        headers = {"X-Remote-User": user} if user is not None else {}

        def log(puzzle_id, activity_type, solver_id, source, conn, timestamp=None):
            run.rows.append((activity_type, solver_id, source))
            return True

        with (
            patch.object(pbrest, "mysql", fake_mysql),
            patch.object(pbrest, "get_one_puzzle", lambda _id: puzzle or _puzzle()),
            patch.object(pbrest, "chat_announce_attention", lambda name: None),
            patch.object(pbrest, "chat_announce_solved", lambda name: None),
            patch.object(pbrest, "chat_say_something", lambda *a, **k: None),
            patch.object(pbrest, "clear_puzzle_solvers", lambda *a, **k: None),
            patch.object(pbrest, "check_round_completion", lambda *a, **k: None),
            patch.object(pblib, "_invalidate_cache", lambda conn: None),
            patch.object(pblib, "log_activity", log),
        ):
            return client.post(path, json=body, headers=headers)

    run.rows = []
    return run


# --- header -> attribution --------------------------------------------------


def test_a_status_change_is_attributed_to_the_user_in_the_header(world, client):
    resp = world(client, "/puzzles/3/status", {"status": "Needs eyes"}, user="alice")
    assert resp.status_code == 200
    assert world.rows == [("status", 205, "puzzleboss")]


def test_a_note_is_attributed_to_the_user_in_the_header(world, client):
    resp = world(
        client, "/puzzles/3/comments", {"comments": "try the acrostic"}, user="alice"
    )
    assert resp.status_code == 200
    assert world.rows == [("comment", 205, "puzzleboss")]


@pytest.mark.parametrize(
    "part,value,expected_type",
    [
        ("xyzloc", "Room 4-159", "change"),
        ("answer", "sneaky", "solve"),
    ],
)
def test_other_edits_by_a_person_are_attributed_too(
    world, client, part, value, expected_type
):
    resp = world(client, f"/puzzles/3/{part}", {part: value}, user="alice")
    assert resp.status_code == 200
    assert world.rows == [(expected_type, 205, "puzzleboss")]


def test_the_recorded_solver_id_is_an_int(world, client):
    world(client, "/puzzles/3/status", {"status": "Critical"}, user="alice")
    assert [type(row[1]) for row in world.rows] == [int]


def test_the_multi_part_update_attributes_every_row_with_one_lookup(world, client):
    resp = world(
        client,
        "/puzzles/3",
        {"status": "WTF", "comments": "help", "xyzloc": "Lobby"},
        user="alice",
    )
    assert resp.status_code == 200
    assert sorted(world.rows) == [
        ("change", 205, "puzzleboss"),
        ("comment", 205, "puzzleboss"),
        ("status", 205, "puzzleboss"),
    ]
    assert world.db.lookups == ["alice"]


# --- everything else stays with the system solver ---------------------------


def test_no_header_stays_system(world, client):
    resp = world(client, "/puzzles/3/status", {"status": "Needs eyes"})
    assert resp.status_code == 200
    assert world.rows == [("status", pblib.SYSTEM_SOLVER_ID, "puzzleboss")]
    assert world.db.lookups == []


@pytest.mark.parametrize("user", ["", "   "])
def test_an_empty_header_stays_system(world, client, user):
    world(client, "/puzzles/3/comments", {"comments": "x"}, user=user)
    assert world.rows == [("comment", 100, "puzzleboss")]
    assert world.db.lookups == []


@pytest.mark.parametrize("user", ["test-suite", "pbmail_inbox", "nobody"])
def test_a_name_that_is_not_a_solver_stays_system_and_is_not_an_error(
    world, client, user
):
    resp = world(client, "/puzzles/3/status", {"status": "Needs eyes"}, user=user)
    assert resp.status_code == 200
    assert world.rows == [("status", 100, "puzzleboss")]


def test_a_failed_lookup_stays_system_and_the_write_still_happens(world, client):
    resp = world(
        client,
        "/puzzles/3/comments",
        {"comments": "x"},
        user="alice",
        db=_FakeDb(fail_lookup=True),
    )
    assert resp.status_code == 200
    assert world.rows == [("comment", 100, "puzzleboss")]


@pytest.mark.parametrize(
    "path,body,expected_type",
    [
        ("/puzzles/3/status", {"status": "Needs eyes", "source": "discord"}, "status"),
        (
            "/puzzles/3/xyzloc",
            {"xyzloc": "Discord Voice 1", "source": "discord"},
            "change",
        ),
        ("/puzzles/3/comments", {"comments": "from discord"}, "comment"),
    ],
)
def test_a_puzzcord_style_request_is_unchanged(
    world, client, path, body, expected_type
):
    """Puzzcord sends no X-Remote-User: system solver, its own source."""
    resp = world(client, path, body)
    assert resp.status_code == 200
    assert world.rows == [(expected_type, 100, body.get("source", "puzzleboss"))]


def test_setting_the_same_status_still_writes_no_row(world, client):
    resp = world(
        client,
        "/puzzles/3/status",
        {"status": "Needs eyes"},
        user="alice",
        puzzle=_puzzle("Needs eyes"),
    )
    assert resp.status_code == 200
    assert world.rows == []


def test_a_solved_puzzle_still_refuses_a_status_whoever_asks(world, client):
    resp = world(
        client,
        "/puzzles/3/status",
        {"status": "Needs eyes"},
        user="alice",
        puzzle=_puzzle("Solved", "ANSWER"),
    )
    assert resp.status_code == 409
    assert world.rows == []


# --- pblib ------------------------------------------------------------------


def test_update_puzzle_field_defaults_to_the_system_solver():
    conn = MagicMock()
    with patch("pblib._invalidate_cache"), patch("pblib.log_activity") as log:
        pblib.update_puzzle_field(3, "status", "Needs eyes", conn, source="bigjimmybot")
    log.assert_called_once_with(3, "status", 100, "bigjimmybot", conn)


def test_update_puzzle_field_normalizes_the_solver_id_to_int():
    conn = MagicMock()
    with patch("pblib._invalidate_cache"), patch("pblib.log_activity") as log:
        pblib.update_puzzle_field(
            3, "status", "Needs eyes", conn, source="puzzleboss", solver_id="205"
        )
    log.assert_called_once_with(3, "status", 205, "puzzleboss", conn)


# --- bigjimmybot: a status change is not work on a puzzle --------------------


def test_solver_last_activity_can_be_limited_to_work_types():
    conn = MagicMock()
    pblib.get_last_activity_for_solver(
        "205", conn, types=pblib.SOLVER_WORK_ACTIVITY_TYPES
    )
    sql, params = conn.cursor.return_value.execute.call_args[0]
    assert "type IN (%s, %s, %s)" in sql
    assert params == (205, "revise", "assignment", "interact")


def test_solver_last_activity_is_any_type_by_default():
    conn = MagicMock()
    pblib.get_last_activity_for_solver(205, conn)
    sql, params = conn.cursor.return_value.execute.call_args[0]
    assert "type" not in sql and params == (205,)


def test_work_types_leave_out_everything_now_attributed_to_people():
    assert not set(pblib.SOLVER_WORK_ACTIVITY_TYPES) & {
        "status",
        "comment",
        "change",
        "solve",
        "create",
    }


def test_bigjimmybot_asks_only_for_work_activity():
    """The auto-assign check compares a sheet edit with the solver's last
    activity. A status change or note must not count, or marking some other
    puzzle 'Needs eyes' would stop the solver being assigned to the puzzle
    whose sheet they edited just before."""
    root = os.path.dirname(WWW)
    with open(os.path.join(root, "bigjimmybot.py")) as f:
        src = f.read()
    calls = re.findall(r"get_solver_by_id_from_db\(([^)]*)\)", src)
    assert calls and all("lastact_types=SOLVER_WORK_ACTIVITY_TYPES" in c for c in calls)


# --- PHP tier: every API helper says who is asking ---------------------------


def test_every_php_api_helper_sends_the_user():
    with open(os.path.join(WWW, "puzzlebosslib.php")) as f:
        src = f.read()
    # readapi, postapi, deleteapi and their three _internal variants
    assert src.count("curl_setopt($curl, CURLOPT_HTTPHEADER, $headers);") == 6
    assert src.count('"X-Remote-User: " . pb_api_user(),') == 6
