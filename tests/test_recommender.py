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


# ── With Last.fm Pro ─────────────────────────────────────────────────────


NS = types.SimpleNamespace


class ProArtist:
    def __init__(self, name):
        self.name = name

    def get_name(self, properly_capitalized=False):
        return self.name.upper()

    def get_similar(self, limit=None):
        return [NS(item=ProArtist("Lastfm Pick"), match=0.42)]

    def get_top_tags(self, limit=None):
        return []

    def get_top_tracks(self, limit=None):
        return [NS(item=NS(title="Hit"), weight=1)]


class ProNetwork:
    def get_artist(self, name):
        return ProArtist(name)


class ResolveOnlyClient:
    """Fails the test if anything but Last.fm track resolution reaches TIDAL."""

    def resolve_track(self, artist, title):
        return make_track(1, title, artist)


def test_lastfm_pro_is_used_for_ride_the_tide_and_orbit(tmp_path):
    rec = Recommender(ProNetwork(), _store(tmp_path, hit=20), ResolveOnlyClient())
    tracks, nudge = rec.build_ride_the_tide()
    assert [(t.artist.name, t.name) for t in tracks] == [("Lastfm Pick", "Hit")]
    assert nudge is None
    assert rec.uses_lastfm()
    assert rec.similar_artists("Seed") == [("Lastfm Pick", 0.42)]
    assert rec.artist_display_name("seed") == "SEED"


# ── Orbit data from TIDAL ────────────────────────────────────────────────


def test_orbit_uses_tidal_without_lastfm_or_pro(tmp_path):
    for network in (None, FakeNetwork("33")):
        rec = Recommender(network, _store(tmp_path), FakeClient())
        assert not rec.uses_lastfm()
        similar = rec.similar_artists("seed")
        assert [name for name, _ in similar] == ["Near", "Far"]  # not the seed itself
        assert similar[0][1] > similar[1][1]
        assert rec.artist_display_name("seed") == "Seed"
        assert rec.artist_display_name("someone else") == "Someone Else"
