#!/usr/bin/env python3
"""bigjimmybot._retry_sheet_activations — self-healing tracker activation.

A sheet whose Apps Script activation failed (in December 2026, Google's
per-user limit on projects.create) used to stay on the quota-heavy
Revisions API for the rest of the hunt. bigjimmy now retries a few per pass;
the properties that matter are that it picks the right puzzles, never more
than the per-pass limit, and backs off rather than hammering a quota that is
already refusing.

Run with: pytest tests/test_bigjimmybot_activation_retry.py -v
"""

import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

RATE_LIMIT = {
    "status": "rate_limited",
    "error": "429 RESOURCE_EXHAUSTED",
    "rate_limited_hits": 1,
}
OK = {"status": "activated", "error": None, "rate_limited_hits": 0}
FAILED = {"status": "failed", "error": "403 PERMISSION_DENIED", "rate_limited_hits": 0}


@pytest.fixture(scope="module")
def bjb_module():
    saved = {
        n: sys.modules.get(n)
        for n in ("MySQLdb", "MySQLdb.cursors", "pbgooglelib", "pblib")
    }
    sys.modules["MySQLdb"] = MagicMock()
    sys.modules["MySQLdb.cursors"] = MagicMock()
    sys.modules["pbgooglelib"] = MagicMock()
    pblib_mock = MagicMock()
    pblib_mock.config = {
        "MYSQL": {"HOST": "h", "USERNAME": "u", "PASSWORD": "p", "DATABASE": "d"}
    }
    pblib_mock.configstruct = {}
    pblib_mock.debug_log = lambda level, msg: None
    sys.modules["pblib"] = pblib_mock
    if isinstance(sys.modules.get("bigjimmybot"), MagicMock):
        del sys.modules["bigjimmybot"]
    import bigjimmybot as mod

    yield mod
    for name, orig in saved.items():
        if orig is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = orig


@pytest.fixture
def bjb(bjb_module):
    """Fresh retry state, a mocked DB that says every puzzle is still
    sheetenabled=0, and a scripted activation function."""
    mod = bjb_module
    conn = MagicMock()
    conn.cursor.return_value.fetchone.return_value = {"sheetenabled": 0}
    outcomes = []
    calls = []
    updates = []
    stats = []

    def fake_activate(drive_id, name, max_retries=None):
        calls.append((name, max_retries))
        return outcomes.pop(0) if outcomes else OK

    with (
        patch.object(mod, "_get_db_connection", lambda: conn),
        patch.object(mod, "try_activate_puzzle_sheet", fake_activate),
        patch.object(mod, "ACTIVATION_ACTIVATED", "activated"),
        patch.object(mod, "ACTIVATION_RATE_LIMITED", "rate_limited"),
        patch.object(
            mod, "update_puzzle_field", lambda pid, f, v, c: updates.append((pid, f, v))
        ),
        patch.object(
            mod, "record_sheet_activation_stats", lambda r, c: stats.append(r["status"])
        ),
        patch.object(mod, "debug_log", lambda *a: None),
        patch.object(mod, "configstruct", {}),
        patch.object(mod, "_activation_backoff_until", 0.0),
        patch.object(mod, "_activation_backoff_seconds", 0.0),
        patch.object(mod, "_activation_puzzle_retry_after", {}),
        patch.object(mod, "_activation_puzzle_failures", {}),
    ):
        yield type(
            "B",
            (),
            dict(
                mod=mod,
                conn=conn,
                outcomes=outcomes,
                calls=calls,
                updates=updates,
                stats=stats,
            ),
        )


def _p(pid, sheetenabled=0, drive_id=None, status="Being worked"):
    return {
        "id": pid,
        "name": f"P{pid}",
        "status": status,
        "sheetenabled": sheetenabled,
        "drive_id": f"d{pid}" if drive_id is None else drive_id,
    }


def test_selects_only_untracked_unsolved_puzzles_with_a_sheet_newest_first(bjb):
    puzzles = [
        _p(1),
        _p(2, sheetenabled=1),
        _p(3, drive_id=""),
        _p(4, drive_id="xxxskippedbyconfigxxx"),
        _p(5, status="Solved"),
        _p(6),
        _p(7),
    ]
    picked = bjb.mod._select_activation_candidates(puzzles, now=1000.0, limit=10)
    assert [p["id"] for p in picked] == [7, 6, 1]


def test_at_most_n_per_pass(bjb):
    bjb.mod.configstruct["BIGJIMMY_ACTIVATION_RETRIES_PER_PASS"] = "2"
    summary = bjb.mod._retry_sheet_activations([_p(i) for i in range(1, 6)], now=1000.0)
    assert summary["attempted"] == 2
    assert [c[0] for c in bjb.calls] == ["P5", "P4"]
    assert all(
        c[1] == 1 for c in bjb.calls
    ), "one attempt each: no in-call retry sleeps"
    assert bjb.updates == [(5, "sheetenabled", 1), (4, "sheetenabled", 1)]
    assert bjb.stats == ["activated", "activated"]


def test_default_is_two_per_pass(bjb):
    summary = bjb.mod._retry_sheet_activations([_p(i) for i in range(1, 6)], now=1000.0)
    assert summary["attempted"] == 2


def test_zero_disables(bjb):
    bjb.mod.configstruct["BIGJIMMY_ACTIVATION_RETRIES_PER_PASS"] = "0"
    assert bjb.mod._retry_sheet_activations([_p(1)], now=1000.0)["attempted"] == 0
    assert bjb.calls == []


def test_rate_limit_stops_the_pass_and_backs_off_exponentially(bjb):
    mod = bjb.mod
    mod.configstruct["BIGJIMMY_ACTIVATION_RETRIES_PER_PASS"] = "5"
    puzzles = [_p(i) for i in range(1, 4)]

    bjb.outcomes[:] = [RATE_LIMIT]
    summary = mod._retry_sheet_activations(puzzles, now=1000.0)
    assert summary == {"attempted": 1, "activated": 0, "rate_limited": 1, "failed": 0}
    assert mod._activation_backoff_seconds == mod._ACTIVATION_RATE_LIMIT_BACKOFF_BASE

    # Inside the backoff window: nothing is attempted at all.
    assert mod._retry_sheet_activations(puzzles, now=1000.0 + 299)["attempted"] == 0
    assert len(bjb.calls) == 1

    # After it: try again; another 429 doubles the pause.
    bjb.outcomes[:] = [RATE_LIMIT]
    mod._retry_sheet_activations(puzzles, now=1000.0 + 301)
    assert (
        mod._activation_backoff_seconds == 2 * mod._ACTIVATION_RATE_LIMIT_BACKOFF_BASE
    )

    # Capped.
    t = 1000.0 + 301
    for _ in range(10):
        t += mod._activation_backoff_seconds + 1
        bjb.outcomes[:] = [RATE_LIMIT]
        mod._retry_sheet_activations(puzzles, now=t)
    assert mod._activation_backoff_seconds == mod._ACTIVATION_RATE_LIMIT_BACKOFF_MAX

    # A success clears the backoff.
    t += mod._activation_backoff_seconds + 1
    bjb.outcomes[:] = [OK]
    mod._retry_sheet_activations(puzzles, now=t)
    assert mod._activation_backoff_seconds == 0
    assert mod._activation_backoff_until == 0


def test_other_failure_backs_off_that_puzzle_only(bjb):
    mod = bjb.mod
    mod.configstruct["BIGJIMMY_ACTIVATION_RETRIES_PER_PASS"] = "1"
    bjb.outcomes[:] = [FAILED]
    mod._retry_sheet_activations([_p(1), _p(2)], now=1000.0)
    assert bjb.calls[-1][0] == "P2"

    # P2 is backing off, so the next pass takes P1; no global pause.
    mod._retry_sheet_activations([_p(1), _p(2)], now=1001.0)
    assert bjb.calls[-1][0] == "P1"
    assert mod._activation_backoff_until == 0

    # P2's second failure doubles its own delay.
    assert (
        mod._activation_puzzle_retry_after[2]
        == 1000.0 + mod._ACTIVATION_PUZZLE_BACKOFF_BASE
    )
    bjb.outcomes[:] = [FAILED]
    later = 1000.0 + mod._ACTIVATION_PUZZLE_BACKOFF_BASE + 1
    mod._retry_sheet_activations([_p(2)], now=later)
    assert (
        mod._activation_puzzle_retry_after[2]
        == later + 2 * mod._ACTIVATION_PUZZLE_BACKOFF_BASE
    )


def test_skips_puzzle_promoted_since_the_pass_began(bjb):
    bjb.conn.cursor.return_value.fetchone.return_value = {"sheetenabled": 1}
    summary = bjb.mod._retry_sheet_activations([_p(1)], now=1000.0)
    assert summary["attempted"] == 0
    assert bjb.calls == []
