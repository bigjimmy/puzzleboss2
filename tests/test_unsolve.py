#!/usr/bin/env python3
"""A solved puzzle stays solved unless puzztech un-solves it.

Found by an exercise in which agents drove Puzzleboss: one set a puzzle to
"Under control" seven seconds after another had entered its answer. The
status write was accepted, leaving an answered puzzle that was not Solved;
the answer was then entered again and the solve announced to Discord twice.

Run with: pytest tests/test_unsolve.py -v
"""

from unittest.mock import MagicMock, patch

import pytest


def _puzzle(status="Solved", answer="INTRUSION", ismeta=0):
    return {"status": "ok", "puzzle": {
        "id": 3, "name": "BuildYourOwnSudoku", "status": status, "answer": answer,
        "ismeta": ismeta, "round_id": 1, "chat_channel_id": "123",
    }}


class World:
    """pbrest with the database and Discord replaced by recorders."""

    def __init__(self, pbrest, client, puzzle, enforce="true", token_ok=False):
        self.pbrest, self.client = pbrest, client
        self.writes, self.said, self.solve_announcements, self.rounds_checked = [], [], [], []
        self.patches = [
            patch.dict(pbrest.configstruct, {"ADMIN_TOKEN_ENFORCE": enforce}),
            patch.object(pbrest, "internal_token_valid", lambda _t: token_ok),
            patch.object(pbrest, "mysql", MagicMock()),
            patch.object(pbrest, "get_one_puzzle", lambda _id: puzzle),
            patch.object(pbrest, "update_puzzle_part_in_db", lambda id, part, value, source="puzzleboss": self.writes.append((part, value))),
            patch.object(pbrest, "chat_say_something", lambda channel, text: self.said.append(text)),
            patch.object(pbrest, "chat_announce_solved", lambda name: self.solve_announcements.append(name)),
            patch.object(pbrest, "chat_announce_attention", lambda name: None),
            patch.object(pbrest, "clear_puzzle_solvers", lambda *a, **k: None),
            patch.object(pbrest, "check_round_completion", lambda round_id, conn: self.rounds_checked.append(round_id)),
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


@pytest.mark.parametrize("status", ["Under control", "Being worked", "Needs eyes", "New", "Unnecessary"])
def test_a_solved_puzzle_refuses_a_new_status_without_the_token(pbrest, client, status):
    with World(pbrest, client, _puzzle()) as w:
        resp = w.post("status", status)
    assert resp.status_code == 403
    assert "Only puzztech" in resp.get_json()["error"]
    assert w.writes == [] and w.said == []


def test_puzztech_can_unsolve_and_the_answer_is_cleared(pbrest, client):
    with World(pbrest, client, _puzzle(), token_ok=True) as w:
        resp = w.post("status", "Being worked")
    assert resp.status_code == 200
    assert w.writes == [("answer", None), ("status", "Being worked")]
    assert len(w.said) == 1 and "un-solved" in w.said[0]
    assert w.solve_announcements == []


def test_unsolving_a_meta_rechecks_its_round(pbrest, client):
    with World(pbrest, client, _puzzle(ismeta=1), token_ok=True) as w:
        w.post("status", "Being worked")
    assert w.rounds_checked == [1]


def test_warn_only_mode_still_allows_it_and_says_so(pbrest, client):
    logged = []
    with World(pbrest, client, _puzzle(), enforce="false") as w, \
         patch.object(pbrest, "debug_log", lambda sev, msg: logged.append((sev, msg))):
        resp = w.post("status", "Being worked")
    assert resp.status_code == 200
    assert any(sev == 2 and "allowed without token" in msg for sev, msg in logged)


def test_an_unsolved_puzzle_changes_status_as_before(pbrest, client):
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w:
        resp = w.post("status", "Under control")
    assert resp.status_code == 200 and w.writes == [("status", "Under control")]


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


def test_a_first_answer_still_solves_and_announces_once(pbrest, client):
    with World(pbrest, client, _puzzle(status="Being worked", answer=None)) as w:
        resp = w.post("answer", "intrusion")
    assert resp.status_code == 200
    assert ("status", "Solved") in w.writes and ("answer", "INTRUSION") in w.writes
    assert w.solve_announcements == ["BuildYourOwnSudoku"]


def test_the_web_tier_attaches_the_token_only_for_puzztech():
    """apicall.php and editpuzzle.php choose the internal-token call for a
    status write only after a puzztech check."""
    import os
    www = os.path.join(os.path.dirname(__file__), "..", "www")
    proxy = open(os.path.join(www, "apicall.php")).read()
    case = proxy[proxy.index('case "puzzle":'):proxy.index('case "round":')]
    assert 'checkpriv("puzztech", getauthenticateduser())' in case
    assert case.index("checkpriv") < case.index("postapi_internal") < case.index("} else {")
    edit = open(os.path.join(www, "editpuzzle.php")).read()
    assert "$part === 'status' && checkpriv(\"puzztech\", getauthenticateduser())" in edit
