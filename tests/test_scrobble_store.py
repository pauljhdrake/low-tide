from __future__ import annotations

import time
import types

import pylast
import pytest

from lowtide.scrobble_store import ScrobbleStore

NS = types.SimpleNamespace


@pytest.fixture
def lastfm(monkeypatch):
    """Stand-in for Last.fm: set .items and .fail, read .time_from."""
    fake = NS(items=[], fail=False, time_from=None)

    class User:
        def __init__(self, username, network):
            pass

        def get_recent_tracks(self, limit, time_from, time_to, stream):
            fake.time_from = time_from
            for artist, ts in fake.items:
                yield NS(timestamp=str(ts), track=NS(artist=NS(name=artist)))
            if fake.fail:
                raise pylast.PyLastError()

    monkeypatch.setattr(pylast, "User", User)
    return fake


def _store(tmp_path, scrobbles=(), fetched_at=0):
    store = ScrobbleStore(str(tmp_path / "s.json"))
    store._scrobbles = list(scrobbles)
    store._fetched_at = fetched_at
    return store


def test_failed_sync_leaves_no_gap(tmp_path, lastfm):
    store = _store(tmp_path, [("A", 100)], fetched_at=150)
    lastfm.items, lastfm.fail = [("C", 300)], True
    assert store.sync(None, "me") == 0
    assert store.scrobbles == [("A", 100)] and store.fetched_at == 150

    lastfm.items, lastfm.fail = [("C", 300), ("B", 200)], False
    assert store.sync(None, "me") == 2
    assert store.scrobbles == [("A", 100), ("B", 200), ("C", 300)]


def test_sync_recovers_gap_from_earlier_failures(tmp_path, lastfm):
    store = _store(tmp_path, [("A", 100)], fetched_at=500)
    store.sync(None, "me")
    assert lastfm.time_from == 101


def test_empty_store_fetches_two_years_even_after_a_failure(tmp_path, lastfm):
    store = _store(tmp_path, fetched_at=500)
    store.sync(None, "me")
    assert time.time() - lastfm.time_from == pytest.approx(2 * 365 * 24 * 3600, abs=5)
