#!/usr/bin/env python3
"""Setting the status a puzzle already has does nothing.

Every 'Needs eyes', 'Critical' or 'WTF' write used to re-announce to
Discord, so a status set again (puzzcord's !eyes from two people,
editpuzzle.php, an automated client) repeated the announcement.

Run with: pytest tests/test_status_noop.py -v
"""

from unittest.mock import MagicMock, patch

import pytest


def _puzzle(status, answer=None):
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


@pytest.fixture
def world(pbrest):
    calls = {"writes": [], "attention": [], "solved": []}

    def run(client, puzzle, status):
        with (
            patch.object(pbrest, "mysql", MagicMock()),
            patch.object(pbrest, "get_one_puzzle", lambda _id: puzzle),
            patch.object(
                pbrest,
                "update_puzzle_part_in_db",
                lambda id, part, value, source="puzzleboss": calls["writes"].append(
                    (part, value)
                ),
            ),
            patch.object(
                pbrest,
                "chat_announce_attention",
                lambda name: calls["attention"].append(name),
            ),
            patch.object(
                pbrest,
                "chat_announce_solved",
                lambda name: calls["solved"].append(name),
            ),
            patch.object(pbrest, "clear_puzzle_solvers", lambda *a, **k: None),
            patch.object(pbrest, "check_round_completion", lambda *a, **k: None),
            patch.object(pbrest.pblib, "log_activity", lambda *a, **k: None),
        ):
            return client.post("/puzzles/3/status", json={"status": status})

    run.calls = calls
    return run


@pytest.mark.parametrize(
    "status",
    ["Needs eyes", "Critical", "WTF", "Being worked", "Under control", "Grind"],
)
def test_the_same_status_again_does_nothing(world, client, status):
    resp = world(client, _puzzle(status), status)
    assert resp.status_code == 200
    assert world.calls == {"writes": [], "attention": [], "solved": []}


@pytest.mark.parametrize("status", ["Needs eyes", "Critical", "WTF"])
def test_a_change_to_an_attention_status_still_announces_once(world, client, status):
    resp = world(client, _puzzle("Being worked"), status)
    assert resp.status_code == 200
    assert world.calls["writes"] == [("status", status)] and world.calls[
        "attention"
    ] == ["SneakyFox"]


def test_an_ordinary_change_still_writes(world, client):
    resp = world(client, _puzzle("Needs eyes"), "Being worked")
    assert resp.status_code == 200
    assert (
        world.calls["writes"] == [("status", "Being worked")]
        and world.calls["attention"] == []
    )


def test_solved_again_is_also_a_quiet_no_op(world, client):
    resp = world(client, _puzzle("Solved", "ANSWER"), "Solved")
    assert resp.status_code == 200
    assert world.calls == {"writes": [], "attention": [], "solved": []}
