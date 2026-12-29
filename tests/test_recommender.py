from __future__ import annotations

import types

from lowtide.play_count_store import PlayCountStore
from lowtide.recommender import _LASTFM_NUDGE, _LASTFM_PRO_NUDGE, Recommender

from conftest import make_track


class LastFMError(Exception):
    def __init__(self, status):
        super().__init__(status)
        self.status = status


class FakeNetwork:
    """A Last.fm network where every artist lookup fails with status."""

    def __init__(self, status):
        self.status = status
        self.calls = 0

    def get_artist(self, name):
        self.calls += 1
        raise LastFMError(self.status)


class FakeClient:
    """Seed has two similar artists, plus itself; each has two top tracks."""

    similar = ["Near", "Seed", "Far"]

    def search(self, query, limit=50):
        names = ["Seed Tribute", "Seed"]
        return {"artists": [types.SimpleNamespace(id=i, name=n) for i, n in enumerate(names)]}

    def get_similar_artists(self, artist):
        assert artist.name == "Seed"
        return [types.SimpleNamespace(id=10 + i, name=n) for i, n in enumerate(self.similar)]

    def get_artist_top_tracks(self, artist, limit=20):
        return [make_track(artist.id * 10 + i, f"{artist.name} {i}", artist.name) for i in range(2)]

    def get_artist_albums(self, artist):
        return ["album"]

    def get_album_tracks(self, album):
        return [make_track(1, "Own song", "Seed")]


def _store(tmp_path, **plays):
    store = PlayCountStore(str(tmp_path / "pc.json"))
    store.merge({f"seed\x00{title}": count for title, count in plays.items()})
    return store


def _names(tracks):
    return [t.name for t in tracks]


def test_ride_the_tide_uses_tidal_when_lastfm_needs_pro(tmp_path):
    network = FakeNetwork("33")
    rec = Recommender(network, _store(tmp_path, hit=20), FakeClient())
    tracks, nudge = rec.build_ride_the_tide()
    assert _names(tracks) == ["Near 0", "Near 1", "Far 0", "Far 1"]
    assert nudge == _LASTFM_PRO_NUDGE
    rec.build_ride_the_tide()
    assert network.calls == 1  # the refusal is remembered


def test_ride_the_tide_without_lastfm(tmp_path):
    rec = Recommender(None, _store(tmp_path, hit=20), FakeClient())
    tracks, nudge = rec.build_ride_the_tide(n=1)
    assert _names(tracks) == ["Near 0"]
    assert nudge == _LASTFM_NUDGE


def test_ride_the_tide_without_similar_artists(tmp_path):
    client = FakeClient()
    client.similar = []
    rec = Recommender(None, _store(tmp_path, hit=20), client)
    assert _names(rec.build_ride_the_tide()[0]) == ["Own song"]


def test_other_lastfm_errors_are_checked_again(tmp_path):
    network = FakeNetwork("11")  # service offline
    rec = Recommender(network, _store(tmp_path, hit=20), FakeClient())
    assert rec._fallback_nudge() is None
    network.status = "33"
    assert rec._fallback_nudge() == _LASTFM_PRO_NUDGE
