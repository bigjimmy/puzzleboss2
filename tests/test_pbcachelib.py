"""Unit tests for pbcachelib — the Redis cache layer.

These tests use a MagicMock in place of the Redis client (pbcachelib.rc),
so they run with no Redis present and no new dependencies. They cover the
two properties the rest of the system relies on:

  1. Fail-safe contract — every operation is a safe no-op / safe default
     both when caching is disabled (rc is None) and when the client raises.
     This is the "Redis down → fall back to DB, never error the request"
     guarantee.
  2. Data semantics — JSON round-tripping, integer key coercion (the
     integer-ID convention), the None-vs-{} distinction in lastact_get_all,
     and the SET NX lock contract.

Real Redis command semantics (actual HSET/SET-NX behavior) are covered by
the integration tests in scripts/test_api_coverage.py against the Docker
Redis container.
"""

import json
from unittest.mock import MagicMock, patch

import pytest

import pbcachelib


@pytest.fixture
def mock_rc():
    """Patch pbcachelib.rc with a fresh MagicMock for the duration of a test."""
    client = MagicMock()
    with patch.object(pbcachelib, "rc", client):
        yield client


@pytest.fixture
def no_rc():
    """Patch pbcachelib.rc to None (caching disabled / Redis unreachable)."""
    with patch.object(pbcachelib, "rc", None):
        yield


# Silence debug_log so failures don't spam; it's exercised, just not asserted.
@pytest.fixture(autouse=True)
def quiet_logs():
    with patch("pbcachelib.debug_log"):
        yield


# ── ensure_cache_initialized: latch only on success, retry otherwise ──────


class TestEnsureCacheInitialized:
    """The init must not latch when the cache is disabled/unreachable, so a
    later config change (REDIS_ENABLED=true during a cutover) is picked up
    without a worker restart — but retries are rate-limited."""

    def _reset(self):
        pbcachelib._cache_initialized = False
        pbcachelib._last_init_attempt = None

    def _config_rows(self, enabled):
        # Mimic the DictCursor rows ensure_cache_initialized reads.
        return [
            {"key": "REDIS_ENABLED", "val": enabled},
            {"key": "REDIS_HOST", "val": "redis"},
            {"key": "REDIS_PORT", "val": "6379"},
        ]

    def test_does_not_latch_when_disabled(self):
        self._reset()
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = self._config_rows("false")
        with patch.object(pbcachelib, "rc", None), patch("pbcachelib.init_cache"):
            pbcachelib.ensure_cache_initialized(conn)
        # rc stayed None → not latched → a future attempt is allowed.
        assert pbcachelib._cache_initialized is False

    def test_latches_once_connected(self):
        self._reset()
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = self._config_rows("true")

        def fake_init(cfg):
            pbcachelib.rc = MagicMock()  # simulate a successful connect

        with (
            patch.object(pbcachelib, "rc", None),
            patch("pbcachelib.init_cache", side_effect=fake_init),
        ):
            try:
                pbcachelib.ensure_cache_initialized(conn)
                assert pbcachelib._cache_initialized is True
            finally:
                pbcachelib.rc = None
                self._reset()

    def test_retry_is_rate_limited(self):
        self._reset()
        conn = MagicMock()
        conn.cursor.return_value.fetchall.return_value = self._config_rows("false")
        with (
            patch.object(pbcachelib, "rc", None),
            patch("pbcachelib.init_cache") as init,
        ):
            pbcachelib.ensure_cache_initialized(conn)  # attempt 1 runs
            pbcachelib.ensure_cache_initialized(conn)  # within interval → skipped
            assert init.call_count == 1
        self._reset()


# ── Fail-safe: caching disabled (rc is None) ──────────────────────────────


class TestFailsafeDisabled:
    """With no client, every op is a safe no-op or safe default."""

    def test_cache_get_returns_none(self, no_rc):
        assert pbcachelib.cache_get("k") is None

    def test_cache_set_noop(self, no_rc):
        # Must not raise.
        pbcachelib.cache_set("k", "v")

    def test_cache_delete_noop(self, no_rc):
        pbcachelib.cache_delete("k")

    def test_lastact_set_noop(self, no_rc):
        pbcachelib.lastact_set(1, {"type": "create"})

    def test_lastact_get_all_returns_none(self, no_rc):
        # None (not {}) — lets callers distinguish "down" from "empty".
        assert pbcachelib.lastact_get_all() is None

    def test_lastact_get_returns_none(self, no_rc):
        assert pbcachelib.lastact_get(1) is None

    def test_lastact_delete_noop(self, no_rc):
        pbcachelib.lastact_delete(1)

    def test_lastact_set_many_noop(self, no_rc):
        pbcachelib.lastact_set_many({1: {"type": "create"}})

    def test_lastact_flush_noop(self, no_rc):
        pbcachelib.lastact_flush()

    def test_lock_acquire_failopen(self, no_rc):
        # With Redis down the lock fails open: everyone "rebuilds", same as
        # having no cache. Returning False here would deadlock /all forever.
        assert pbcachelib.try_acquire_rebuild_lock() is True

    def test_lock_release_noop(self, no_rc):
        pbcachelib.release_rebuild_lock()


# ── Fail-safe: client raises ──────────────────────────────────────────────


class TestFailsafeOnException:
    """If the live client raises, wrappers swallow and return safe defaults —
    a Redis blip must never escape as a 500."""

    def test_cache_get_swallows(self, mock_rc):
        mock_rc.get.side_effect = RuntimeError("connection reset")
        assert pbcachelib.cache_get("k") is None

    def test_cache_set_swallows(self, mock_rc):
        mock_rc.set.side_effect = RuntimeError("boom")
        pbcachelib.cache_set("k", "v")  # no raise

    def test_cache_delete_swallows(self, mock_rc):
        mock_rc.delete.side_effect = RuntimeError("boom")
        pbcachelib.cache_delete("k")

    def test_lastact_flush_swallows(self, mock_rc):
        mock_rc.delete.side_effect = RuntimeError("boom")
        pbcachelib.lastact_flush()

    def test_lastact_flush_deletes_whole_hash(self, mock_rc):
        pbcachelib.lastact_flush()
        mock_rc.delete.assert_called_once_with(pbcachelib.LASTACT_KEY)

    def test_lastact_set_swallows(self, mock_rc):
        mock_rc.hset.side_effect = RuntimeError("boom")
        pbcachelib.lastact_set(1, {"type": "create"})

    def test_lastact_get_all_swallows(self, mock_rc):
        mock_rc.hgetall.side_effect = RuntimeError("boom")
        assert pbcachelib.lastact_get_all() is None

    def test_lastact_get_swallows(self, mock_rc):
        mock_rc.hget.side_effect = RuntimeError("boom")
        assert pbcachelib.lastact_get(1) is None

    def test_lastact_delete_swallows(self, mock_rc):
        mock_rc.hdel.side_effect = RuntimeError("boom")
        pbcachelib.lastact_delete(1)

    def test_lastact_set_many_swallows(self, mock_rc):
        mock_rc.hset.side_effect = RuntimeError("boom")
        pbcachelib.lastact_set_many({1: {"type": "create"}})

    def test_lock_acquire_failopen_on_exception(self, mock_rc):
        mock_rc.set.side_effect = RuntimeError("boom")
        assert pbcachelib.try_acquire_rebuild_lock() is True


# ── cache_get/set/delete contracts ────────────────────────────────────────


class TestCacheBlobOps:
    def test_cache_get_passes_key(self, mock_rc):
        mock_rc.get.return_value = "cached-value"
        assert pbcachelib.cache_get("puzzleboss:all") == "cached-value"
        mock_rc.get.assert_called_once_with("puzzleboss:all")

    def test_cache_set_uses_ttl(self, mock_rc):
        pbcachelib.cache_set("puzzleboss:all", "blob", ttl=15)
        mock_rc.set.assert_called_once_with("puzzleboss:all", "blob", ex=15)

    def test_cache_set_default_ttl(self, mock_rc):
        pbcachelib.cache_set("k", "v")
        _, kwargs = mock_rc.set.call_args
        assert kwargs["ex"] == pbcachelib.CACHE_TTL

    def test_cache_delete_passes_key(self, mock_rc):
        pbcachelib.cache_delete("puzzleboss:all")
        mock_rc.delete.assert_called_once_with("puzzleboss:all")


# ── lastact hash semantics ────────────────────────────────────────────────


class TestLastactHash:
    def test_set_encodes_json_with_string_int_key(self, mock_rc):
        row = {
            "id": 9,
            "puzzle_id": 42,
            "type": "revise",
            "time": "2026-01-01T00:00:00",
        }
        pbcachelib.lastact_set(42, row)
        mock_rc.hset.assert_called_once()
        args = mock_rc.hset.call_args[0]
        assert args[0] == pbcachelib.LASTACT_KEY
        assert args[1] == "42"  # field is str(int(pid))
        assert json.loads(args[2]) == row  # value is JSON

    def test_set_coerces_string_pid(self, mock_rc):
        # Integer-ID convention: a string pid is normalized to str(int(pid)).
        pbcachelib.lastact_set("042", {"type": "create"})
        assert mock_rc.hset.call_args[0][1] == "42"

    def test_get_all_decodes_to_int_keyed_dict(self, mock_rc):
        mock_rc.hgetall.return_value = {
            "1": json.dumps({"id": 5, "type": "create"}),
            "42": json.dumps({"id": 9, "type": "revise"}),
        }
        result = pbcachelib.lastact_get_all()
        assert result == {
            1: {"id": 5, "type": "create"},
            42: {"id": 9, "type": "revise"},
        }
        # Keys are ints, not strings (so callers can match puzzle["id"]).
        assert all(isinstance(k, int) for k in result)

    def test_get_all_is_single_hgetall_no_per_field_reads(self, mock_rc):
        # The whole lastact map is fetched in ONE HGETALL — never one read per
        # puzzle. This is the structural guard against an N+1 in the /all attach
        # path (which the integration latency test can't catch at small scale):
        # _attach_lastact calls _get_lastact_map → lastact_get_all once, and
        # the per-puzzle graft is pure in-memory dict access.
        mock_rc.hgetall.return_value = {
            str(i): json.dumps({"id": i, "type": "revise"}) for i in range(1, 300)
        }
        pbcachelib.lastact_get_all()
        assert mock_rc.hgetall.call_count == 1
        mock_rc.hgetall.assert_called_once_with(pbcachelib.LASTACT_KEY)
        # No per-field hget calls — the map comes from the single hgetall.
        mock_rc.hget.assert_not_called()

    def test_get_all_empty_returns_empty_dict_not_none(self, mock_rc):
        # Redis up but hash empty → {} (distinct from None = Redis down).
        mock_rc.hgetall.return_value = {}
        assert pbcachelib.lastact_get_all() == {}

    def test_get_all_skips_corrupt_entry(self, mock_rc):
        # One malformed value must degrade only that puzzle (caller falls back
        # to DB for it), not return None for the whole map. Redis being up,
        # this is a data-quality issue, not a connectivity one.
        mock_rc.hgetall.return_value = {
            "1": json.dumps({"id": 5, "type": "create"}),
            "2": "}{ not json",
            "3": json.dumps({"id": 9, "type": "revise"}),
        }
        result = pbcachelib.lastact_get_all()
        assert result == {
            1: {"id": 5, "type": "create"},
            3: {"id": 9, "type": "revise"},
        }
        assert 2 not in result  # corrupt entry skipped, not fatal

    def test_get_single_decodes(self, mock_rc):
        mock_rc.hget.return_value = json.dumps({"id": 9, "type": "revise"})
        assert pbcachelib.lastact_get(42) == {"id": 9, "type": "revise"}
        mock_rc.hget.assert_called_once_with(pbcachelib.LASTACT_KEY, "42")

    def test_get_single_missing_returns_none(self, mock_rc):
        mock_rc.hget.return_value = None
        assert pbcachelib.lastact_get(42) is None

    def test_delete_passes_string_field(self, mock_rc):
        pbcachelib.lastact_delete(42)
        mock_rc.hdel.assert_called_once_with(pbcachelib.LASTACT_KEY, "42")

    def test_set_many_builds_mapping(self, mock_rc):
        rows = {1: {"type": "create"}, 2: {"type": "revise"}}
        pbcachelib.lastact_set_many(rows)
        _, kwargs = mock_rc.hset.call_args
        mapping = kwargs["mapping"]
        assert set(mapping) == {"1", "2"}
        assert json.loads(mapping["1"]) == {"type": "create"}

    def test_set_many_empty_is_noop(self, mock_rc):
        pbcachelib.lastact_set_many({})
        mock_rc.hset.assert_not_called()


# ── rebuild lock ──────────────────────────────────────────────────────────


class TestRebuildLock:
    def test_acquire_uses_set_nx_with_ttl(self, mock_rc):
        mock_rc.set.return_value = True
        assert pbcachelib.try_acquire_rebuild_lock() is True
        mock_rc.set.assert_called_once_with(
            pbcachelib.LOCK_KEY, "1", nx=True, ex=pbcachelib.LOCK_TTL
        )

    def test_acquire_returns_false_when_held(self, mock_rc):
        # redis SET NX returns None when the key already exists.
        mock_rc.set.return_value = None
        assert pbcachelib.try_acquire_rebuild_lock() is False

    def test_release_deletes_lock_key(self, mock_rc):
        pbcachelib.release_rebuild_lock()
        mock_rc.delete.assert_called_once_with(pbcachelib.LOCK_KEY)


# ── invalidate_all_cache: deletion + observability ───────────────────────


class TestInvalidateAllCache:
    def test_deletes_blob_and_counts(self, mock_rc):
        conn = MagicMock()
        with (
            patch("pbcachelib.increment_botstat") as inc,
            patch("pbcachelib.ensure_cache_initialized"),
        ):
            pbcachelib.invalidate_all_cache(conn)
        mock_rc.delete.assert_called_once_with(pbcachelib.CACHE_KEY)
        inc.assert_called_once_with("cache_invalidations_total", conn)

    def test_bumps_the_generation_before_deleting(self, mock_rc):
        with (
            patch("pbcachelib.increment_botstat"),
            patch("pbcachelib.ensure_cache_initialized"),
        ):
            pbcachelib.invalidate_all_cache(MagicMock())
        names = [c[0] for c in mock_rc.method_calls if c[0] in ("incr", "delete")]
        assert names == ["incr", "delete"]
        mock_rc.incr.assert_called_once_with(pbcachelib.GENERATION_KEY)

    def test_stats_failure_does_not_block_delete(self, mock_rc):
        # The counter is fail-safe: a botstat error must not stop the
        # invalidation. increment_botstat already swallows internally; here we
        # assert the delete still happens even if it were to raise.
        conn = MagicMock()
        with (
            patch(
                "pbcachelib.increment_botstat", side_effect=RuntimeError("stats down")
            ),
            patch("pbcachelib.ensure_cache_initialized"),
        ):
            try:
                pbcachelib.invalidate_all_cache(conn)
            except RuntimeError:
                pytest.fail("invalidate_all_cache let a stats error escape")
        mock_rc.delete.assert_called_once_with(pbcachelib.CACHE_KEY)


# ── observability: transition logging + new counters ──────────────────────


class TestObservability:
    def _reset_health(self):
        pbcachelib._redis_healthy = None

    def test_error_logs_warning_then_info_on_repeat(self, mock_rc):
        # First failure after health → SEV2 (warning); subsequent → SEV3.
        self._reset_health()
        pbcachelib._redis_healthy = True
        mock_rc.get.side_effect = RuntimeError("down")
        with patch("pbcachelib.debug_log") as log:
            pbcachelib.cache_get("k")  # first failure
            pbcachelib.cache_get("k")  # second failure
        sevs = [c.args[0] for c in log.call_args_list]
        assert 2 in sevs  # warned on transition
        assert sevs.count(2) == 1  # only once
        self._reset_health()

    def test_recovery_logged_once(self, mock_rc):
        self._reset_health()
        pbcachelib._redis_healthy = False
        mock_rc.get.return_value = "v"
        with patch("pbcachelib.debug_log") as log:
            pbcachelib.cache_get("k")
        # A SEV3 "recovered" line is emitted on down→up.
        assert any("recovered" in str(c.args[1]).lower() for c in log.call_args_list)
        self._reset_health()

    def test_write_through_failure_increments_counter(self, mock_rc):
        self._reset_health()
        mock_rc.hset.side_effect = RuntimeError("down")
        with patch("pbcachelib._incr") as incr:
            pbcachelib.lastact_set(1, {"type": "create"})
        incr.assert_called_once_with("cache_write_through_failures_total")
        self._reset_health()

    def test_cold_start_backfill_increments_counter(self, mock_rc):
        self._reset_health()
        with patch("pbcachelib._incr") as incr:
            pbcachelib.lastact_set_many({1: {"type": "create"}, 2: {"type": "revise"}})
        incr.assert_called_once_with("cache_cold_start_backfills_total")
        self._reset_health()


# ── stale rebuilds: a result read before a concurrent write is not cached ──


class FakeRedis:
    """Just enough Redis to run the real compare-and-set logic."""

    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, ex=None, nx=False):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, "0")) + 1)
        return int(self.data[key])

    def eval(self, script, numkeys, key, generation_key, value, ttl, generation):
        assert script is pbcachelib._SET_IF_GENERATION and numkeys == 2
        if (self.data.get(generation_key) or "0") == generation:
            self.data[key] = value
            return 1
        return 0


@pytest.fixture
def fake_rc():
    client = FakeRedis()
    with (
        patch.object(pbcachelib, "rc", client),
        patch("pbcachelib.increment_botstat"),
        patch("pbcachelib.ensure_cache_initialized"),
    ):
        yield client


class TestStaleRebuild:
    KEY = pbcachelib.CACHE_KEY

    def test_rebuild_with_no_concurrent_write_is_cached(self, fake_rc):
        generation = pbcachelib.blob_generation()
        assert pbcachelib.cache_set_if_current(self.KEY, "fresh", generation) is True
        assert fake_rc.get(self.KEY) == "fresh"

    def test_rebuild_that_raced_a_write_is_not_cached(self, fake_rc):
        """The race: read DB (old data) -> writer commits and invalidates ->
        rebuild tries to store. Without the check the old data would be
        served for the whole TTL."""
        generation = pbcachelib.blob_generation()  # rebuild starts, reads the DB
        pbcachelib.invalidate_all_cache(MagicMock())  # a write lands meanwhile
        assert pbcachelib.cache_set_if_current(self.KEY, "stale", generation) is False
        assert fake_rc.get(self.KEY) is None  # next request rebuilds fresh

        generation = pbcachelib.blob_generation()
        assert pbcachelib.cache_set_if_current(self.KEY, "fresh", generation) is True
        assert fake_rc.get(self.KEY) == "fresh"

    def test_generation_survives_only_as_a_counter(self, fake_rc):
        assert pbcachelib.blob_generation() == "0"
        pbcachelib.invalidate_all_cache(MagicMock())
        pbcachelib.invalidate_all_cache(MagicMock())
        assert pbcachelib.blob_generation() == "2"

    def test_unknown_generation_is_never_cached(self, fake_rc):
        assert pbcachelib.cache_set_if_current(self.KEY, "x", None) is False
        assert fake_rc.get(self.KEY) is None

    def test_redis_off_or_erroring_fails_safe(self, no_rc):
        assert pbcachelib.blob_generation() is None
        assert pbcachelib.cache_set_if_current(self.KEY, "x", "0") is False

    def test_redis_errors_are_swallowed(self, mock_rc):
        mock_rc.get.side_effect = RuntimeError("down")
        mock_rc.eval.side_effect = RuntimeError("down")
        assert pbcachelib.blob_generation() is None
        assert pbcachelib.cache_set_if_current(self.KEY, "x", "0") is False
