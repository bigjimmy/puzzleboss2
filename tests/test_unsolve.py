#!/usr/bin/env python3
"""A solved puzzle stays solved until it is deliberately un-solved.

Found by an exercise in which agents drove Puzzleboss: one set a puzzle to
"Under control" seven seconds after another had entered its answer. The
status write was accepted, leaving an answered puzzle that was not Solved;
the answer was then entered again and the solve announced to Discord twice.

A solved puzzle's status can no longer be overwritten. Un-solving is asked
for by clearing the answer. The API accepts that from anyone it trusts
(puzzcord's role-gated !unsolved sends exactly that, with no token); the web
tier allows it for puzztech only.

Run with: pytest tests/test_unsolve.py -v
"""

from unittest.mock import MagicMock, patch

import pytest


def _puzzle(status="Solved", answer="INTRUSION", ismeta=0):
    return {
        "status": "ok",
        "puzzle": {
            "id": 3,
            "name": "BuildYourOwnSudoku",
            "status": status,
            "answer": answer,
            "ismeta": ismeta,
            "round_id": 1,
            "chat_channel_id": "123",
        },
    }


class World:
    """pbrest with the database and Discord replaced by recorders."""

    def __init__(self, pbrest, client, puzzle):
        self.pbrest, self.client = pbrest, client
        self.writes, self.said, self.solve_announcements, self.rounds_checked = (
            [],
            [],
            [],
            [],
        )
        self.patches = [
            # No token anywhere: this must work for puzzcord, which has none.
            patch.dict(pbrest.configstruct, {"ADMIN_TOKEN_ENFORCE": "true"}),
            patch.object(pbrest, "internal_token_valid", lambda _t: False),
            patch.object(pbrest, "mysql", MagicMock()),
            patch.object(pbrest, "get_one_puzzle", lambda _id: puzzle),
            patch.object(
                pbrest,
                "update_puzzle_part_in_db",
                lambda id, part, value, source="puzzleboss": self.writes.append(
                    (part, value)
                ),
            ),
            patch.object(
                pbrest,
                "chat_say_something",
                lambda channel, text: self.said.append(text),
            ),
            patch.object(
                pbrest,
                "chat_announce_solved",
                lambda name: self.solve_announcements.append(name),
            ),
            patch.object(pbrest, "chat_announce_attention", lambda name: None),
            patch.object(pbrest, "clear_puzzle_solvers", lambda *a, **k: None),
            patch.object(
                pbrest,
                "check_round_completion",
                lambda round_id, conn: self.rounds_checked.append(round_id),
            ),
            patch.object(pbrest.pblib, "log_activity", lambda *a, **k: None),
        ]

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()

    def post(self, part, value):
        return self.client.post(f"/puzzles/3/{part}", json={part: value})


@pytest.mark.parametrize(
    "status", ["Under control", "Being worked", "Needs eyes", "New", "Unnecessary"]
)
def test_a_solved_puzzle_refuses_a_new_status(pbrest, client, status):
    with World(pbrest, client, _puzzle()) as w:
        resp = w.post("status", status)
    assert resp.status_code == 409
    assert (
        "is solved" in resp.get_json()["error"]
        and "clear its answer" in resp.get_json()["error"]
    )
    assert w.writes == [] and w.said == []


@pytest.mark.parametrize("empty", [None, ""])
def test_clearing_the_answer_unsolves(pbrest, client, empty):
    with World(pbrest, client, _puzzle()) as w:
        resp = w.post("answer", empty)
    assert resp.status_code == 200
    assert w.writes == [("answer", None), ("status", "Being worked")]
    assert len(w.said) == 1 and "un-solved" in w.said[0]
    assert w.solve_announcements == []


def test_puzzcords_unsolved_command_still_works(pbrest, client):
    """!unsolved posts answer=None and then status='Being worked', one part
    at a time, with no token."""
    with World(pbrest, client, _puzzle()) as w:
        assert w.post("answer", None).status_code == 200
    # the second request sees the puzzle as the first one left it
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w2:
        assert w2.post("status", "Being worked").status_code == 200
    assert w.writes == [("answer", None), ("status", "Being worked")]


def test_puzzcords_solved_command_still_works(pbrest, client):
    """!solved ANSWER posts the answer, with no token."""
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w:
        resp = w.post("answer", "INTRUSION")
    assert resp.status_code == 200
    assert ("status", "Solved") in w.writes and ("answer", "INTRUSION") in w.writes
    assert w.solve_announcements == ["BuildYourOwnSudoku"]


def test_unsolving_a_meta_rechecks_its_round(pbrest, client):
    with World(pbrest, client, _puzzle(ismeta=1)) as w:
        w.post("answer", None)
    assert w.rounds_checked == [1]


def test_an_unsolved_puzzle_changes_status_as_before(pbrest, client):
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w:
        resp = w.post("status", "Under control")
    assert resp.status_code == 200 and w.writes == [("status", "Under control")]


def test_clearing_the_answer_of_an_unsolved_puzzle_does_nothing(pbrest, client):
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w:
        resp = w.post("answer", "")
    assert resp.status_code == 200 and w.writes == [] and w.said == []


def test_entering_the_same_answer_again_does_nothing(pbrest, client):
    with World(pbrest, client, _puzzle()) as w:
        resp = w.post("answer", "intrusion")
    assert resp.status_code == 200
    assert resp.get_json()["puzzle"]["answer"] == "INTRUSION"
    assert w.writes == [] and w.solve_announcements == []


def test_correcting_the_answer_of_a_solved_puzzle_is_not_a_new_solve(pbrest, client):
    with World(pbrest, client, _puzzle(answer="INTRUSOIN")) as w:
        resp = w.post("answer", "Intrusion")
    assert resp.status_code == 200
    assert w.writes == [("answer", "INTRUSION")]
    assert w.solve_announcements == []


def test_the_web_tier_lets_only_puzztech_clear_an_answer():
    """apicall.php and editpuzzle.php refuse an answer-clearing write from a
    user without puzztech, before anything reaches the API."""
    import os

    www = os.path.join(os.path.dirname(__file__), "..", "www")
    proxy = open(os.path.join(www, "apicall.php")).read()
    case = proxy[proxy.index('case "puzzle":') : proxy.index('case "round":')]
    assert '$clears_answer && !checkpriv("puzztech", getauthenticateduser())' in case
    assert case.index("http_response_code(403)") < case.index("respond(postapi(")
    assert (
        "postapi_internal" not in case
    )  # no token involved: the API stays open to puzzcord
    edit = open(os.path.join(www, "editpuzzle.php")).read()
    assert (
        "$part === 'answer' && trim((string)$value) === '' && !checkpriv(\"puzztech\", getauthenticateduser())"
        in edit
    )
    modal = open(os.path.join(www, "add-generic.js")).read()
    assert (
        "apiparam2=answer"
        in modal[
            modal.index("async function unsolvePuzzle") : modal.index(
                "function updateTags"
            )
        ]
    )
