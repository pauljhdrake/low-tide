from __future__ import annotations

import logging
import math
import threading
from enum import IntEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from lowtide.play_count_store import PlayCountStore
    from lowtide.tidal_client import TidalClient

log = logging.getLogger(__name__)

_LASTFM_NUDGE = (
    "Tip: if you have Last.fm Pro, add it in config.json for recommendations based on Last.fm data. "
    "See github.com/pauljhdrake/low-tide for setup instructions."
)

_LASTFM_PRO_NUDGE = (
    "Last.fm now needs a Pro subscription for recommendations, "
    "so these come from TIDAL instead."
)

# Last.fm error code: the API key's owner has no Pro subscription. Since
# December 2026 this covers every read method; scrobbling is exempt.
_LASTFM_PRO_REQUIRED = "33"

# How much a matching mood tag boosts a candidate's score
_TAG_BOOST = 0.3

# Most tracks by one artist in Ride the Tide, unless there's too little else
_RIDE_TRACKS_PER_ARTIST = 2


class DiscoveryMode(IntEnum):
    ESSENTIAL = 0
    BALANCED = 1
    ADVENTUROUS = 2


# Per-mode tuning knobs
_MODE_PARAMS: dict[DiscoveryMode, dict] = {
    DiscoveryMode.ESSENTIAL:   dict(sim_threshold=0.25, artist_limit=8,  novelty_mul=0.4, top_tracks=3),
    DiscoveryMode.BALANCED:    dict(sim_threshold=0.0,  artist_limit=15, novelty_mul=1.0, top_tracks=3),
    DiscoveryMode.ADVENTUROUS: dict(sim_threshold=0.0,  artist_limit=25, novelty_mul=2.0, top_tracks=3),
}


def _novelty(play_count: int) -> float:
    return 1.0 / (1.0 + math.log1p(play_count))


def _space_artists(tracks: list[tuple[str, object]]) -> list:
    """Order ranked (artist, track) pairs so that every artist's first track
    comes before anyone's second, and so on. Returns the tracks."""
    seen: dict[str, int] = {}
    rounds = []
    for artist, track in tracks:
        rounds.append((seen.get(artist, 0), track))
        seen[artist] = seen.get(artist, 0) + 1
    return [track for _, track in sorted(rounds, key=lambda r: r[0])]


def _artist_tags(lastfm_artist, limit: int = 5) -> set[str]:
    try:
        return {t.item.name.lower() for t in lastfm_artist.get_top_tags(limit=limit)}
    except Exception:
        return set()


class Recommender:
    """
    Builds recommendation queues using Last.fm similarity data and the local
    play count store. Falls back to TIDAL-only logic when Last.fm is not configured,
    and includes a nudge message prompting the user to set it up.
    """

    def __init__(self, network, store: PlayCountStore, client: TidalClient) -> None:
        self._network = network  # pylast.LastFMNetwork or None
        self._store = store
        self._client = client
        self._similar_cache: dict[str, list[tuple[str, float]]] = {}
        self._similar_lock = threading.Lock()
        self._lastfm_refused: bool | None = None  # None until checked

    @property
    def has_lastfm(self) -> bool:
        return self._network is not None

    def lastfm_needs_pro(self) -> bool:
        """Whether Last.fm refuses reads because the API key's owner has no Pro
        subscription. Blocks on a request until there is a definite answer,
        which is then kept until restart.

        Callers skip over individual Last.fm failures, so without this check a
        refused API key looks like an empty result.
        """
        if not self.has_lastfm:
            return False
        if self._lastfm_refused is None:
            try:
                self._network.get_artist("Radiohead").get_similar(limit=1)
                self._lastfm_refused = False
            except Exception as e:
                if str(getattr(e, "status", "")) != _LASTFM_PRO_REQUIRED:
                    log.debug("Last.fm check failed: %s", e)
                    return False  # may be temporary, so check again next time
                log.warning("Last.fm refused the API key: %s", e)
                self._lastfm_refused = True
        return self._lastfm_refused

    def uses_lastfm(self) -> bool:
        """Whether recommendations come from Last.fm rather than TIDAL."""
        return self.has_lastfm and not self.lastfm_needs_pro()

    def _fallback_nudge(self) -> str | None:
        """Why Last.fm can't be used for recommendations, or None if it can."""
        if not self.has_lastfm:
            return _LASTFM_NUDGE
        return _LASTFM_PRO_NUDGE if self.lastfm_needs_pro() else None

    # ── Public API ────────────────────────────────────────────────────────

    def similar_artists(
        self, artist_name: str, mode: DiscoveryMode = DiscoveryMode.BALANCED
    ) -> list[tuple[str, float]]:
        """
        Similar artists for the orbit view, as [(name, match), ...] sorted by
        match. They come from Last.fm if it can be used, else from TIDAL, which
        only ranks artists, so there match just reflects the order. The Adventure Dial picks how far out to look:
        Essential keeps the closest few, Adventurous skips past the obvious
        neighbours. Results are cached per artist.
        """
        if not artist_name:
            return []
        key = artist_name.lower()
        with self._similar_lock:
            cached = self._similar_cache.get(key)
        if cached is None:
            try:
                if self.uses_lastfm():
                    found = [
                        (getattr(sim.item, "name", "") or "", float(sim.match))
                        for sim in self._network.get_artist(artist_name).get_similar(limit=30)
                    ]
                else:
                    seed = self._find_tidal_artist(artist_name)
                    similar = self._client.get_similar_artists(seed)[:30] if seed else []
                    found = [
                        (getattr(a, "name", "") or "", 1.0 - rank / len(similar))
                        for rank, a in enumerate(similar)
                    ]
                cached = [(name, match) for name, match in found if name and name.lower() != key]
            except Exception as e:
                log.debug("similar artists failed for %s: %s", artist_name, e)
                return []  # don't cache failures, so a retry can succeed
            with self._similar_lock:
                self._similar_cache[key] = cached
        if mode == DiscoveryMode.ESSENTIAL:
            return [s for s in cached if s[1] >= 0.25][:7]
        if mode == DiscoveryMode.ADVENTUROUS:
            # Skip the closest few and take every other one further out.
            return cached[3:][::2][:11]
        return cached[:9]

    def artist_display_name(self, artist_name: str) -> str:
        """The proper spelling of an artist name (play counts are stored
        lower-cased), from Last.fm or TIDAL. Falls back to title case."""
        try:
            if self.uses_lastfm():
                name = self._network.get_artist(artist_name).get_name(properly_capitalized=True)
            else:
                name = getattr(self._find_tidal_artist(artist_name), "name", "") or ""
                if name.lower() != artist_name.lower():
                    name = ""  # only a near match, so a different artist
            if name:
                return name
        except Exception as e:
            log.debug("artist name lookup failed for %s: %s", artist_name, e)
        return artist_name.title()

    # ── Recommendation queues ─────────────────────────────────────────────

    def build_track_radio(
        self, track, n: int = 25, mode: DiscoveryMode = DiscoveryMode.BALANCED
    ) -> tuple[list, str | None]:
        """
        Contextual radio seeded from a specific track.
        Returns (tidal_tracks, nudge_message_or_None).
        """
        nudge = self._fallback_nudge()
        if nudge is None:
            return self._lastfm_track_radio(track, n, mode), None
        return self._fallback_track_radio(track, n), nudge

    def build_ride_the_tide(
        self, n: int = 25, mode: DiscoveryMode = DiscoveryMode.BALANCED
    ) -> tuple[list, str | None]:
        """
        General recommendations based on overall listening history.
        Returns (tidal_tracks, nudge_message_or_None).
        """
        nudge = self._fallback_nudge()
        if nudge is None:
            return self._lastfm_ride_the_tide(n, mode), None
        return self._fallback_ride_the_tide(n, mode), nudge

    def build_genre_playlist(
        self, genre: str, n: int = 20, mode: DiscoveryMode = DiscoveryMode.BALANCED
    ) -> tuple[list, str | None]:
        """
        Build a playlist for a given Last.fm tag/genre.
        Returns (tidal_tracks, nudge_message_or_None).
        """
        nudge = self._fallback_nudge()
        if nudge is None:
            return self._lastfm_genre_playlist(genre, n, mode), None
        return self._fallback_genre_playlist(genre, n), nudge

    # ── Last.fm: genre playlist ───────────────────────────────────────────

    def _lastfm_genre_playlist(self, genre: str, n: int, mode: DiscoveryMode) -> list:
        p = _MODE_PARAMS[mode]
        tag = self._network.get_tag(genre)
        candidates: dict[tuple[str, str], float] = {}

        # Direct: top tracks for this tag (highest signal)
        try:
            for item in tag.get_top_tracks(limit=50):
                a = getattr(item.item, "artist", None)
                a_name = getattr(a, "name", "") if a else ""
                t_name = getattr(item.item, "title", "") or ""
                if a_name and t_name:
                    candidates[(a_name, t_name)] = float(item.weight or 1)
        except Exception as e:
            log.debug("genre playlist: top tracks failed for %s: %s", genre, e)

        # Broader: top artists for this tag → their top tracks
        try:
            for item in tag.get_top_artists(limit=p["artist_limit"]):
                a_name = getattr(item.item, "name", "") or ""
                artist_weight = float(item.weight or 1) * 0.6
                try:
                    for tt in item.item.get_top_tracks(limit=p["top_tracks"]):
                        t_name = getattr(tt.item, "title", "") or ""
                        if not t_name:
                            continue
                        key = (a_name, t_name)
                        if key not in candidates or candidates[key] < artist_weight:
                            candidates[key] = artist_weight
                except Exception:
                    pass
        except Exception as e:
            log.debug("genre playlist: top artists failed for %s: %s", genre, e)

        return self._score_and_resolve(candidates, {genre.lower()}, n, mode)

    # ── Last.fm: track radio ──────────────────────────────────────────────

    def _lastfm_track_radio(self, track, n: int, mode: DiscoveryMode) -> list:
        p = _MODE_PARAMS[mode]
        artist_name = getattr(getattr(track, "artist", None), "name", "") or ""
        title = getattr(track, "name", "") or ""

        # 1. Seed track tags — used for soft mood boosting
        seed_tags: set[str] = set()
        try:
            lastfm_track = self._network.get_track(artist_name, title)
            seed_tags = {t.item.name.lower() for t in lastfm_track.get_top_tags(limit=5)}
        except Exception as e:
            log.debug("track radio: seed tag lookup failed: %s", e)

        # 2. Similar tracks (direct signal)
        candidates: dict[tuple[str, str], float] = {}
        try:
            for item in lastfm_track.get_similar(limit=50):
                a = getattr(item.item, "artist", None)
                a_name = getattr(a, "name", "") if a else ""
                t_name = getattr(item.item, "title", "") or ""
                if a_name and t_name:
                    candidates[(a_name, t_name)] = float(item.match)
        except Exception as e:
            log.debug("track radio: get_similar failed: %s", e)

        # 3. Similar artists → their top tracks (broader pool)
        try:
            lastfm_artist = self._network.get_artist(artist_name)
            for sim in lastfm_artist.get_similar(limit=p["artist_limit"]):
                artist_sim = float(sim.match)
                sim_name = getattr(sim.item, "name", "") or ""
                sim_tags = _artist_tags(sim.item)
                tag_overlap = len(seed_tags & sim_tags)
                boost = 1.0 + _TAG_BOOST * tag_overlap
                try:
                    for tt in sim.item.get_top_tracks(limit=p["top_tracks"]):
                        t_name = getattr(tt.item, "title", "") or ""
                        if not t_name:
                            continue
                        key = (sim_name, t_name)
                        score = artist_sim * boost * 0.7  # discount vs direct similar tracks
                        if key not in candidates or candidates[key] < score:
                            candidates[key] = score
                except Exception:
                    pass
        except Exception as e:
            log.debug("track radio: similar artists failed: %s", e)

        return self._score_and_resolve(candidates, seed_tags, n, mode)

    # ── Last.fm: ride the tide ────────────────────────────────────────────

    def _lastfm_ride_the_tide(self, n: int, mode: DiscoveryMode) -> list:
        top_artists = self._store.top_artists(limit=10)
        if not top_artists:
            # Cold start: no local play counts yet – query Last.fm directly
            try:
                import pylast
                user = self._network.get_authenticated_user()
                items = user.get_top_artists(period=pylast.PERIOD_1MONTH, limit=10)
                top_artists = [
                    (getattr(item.item, "name", ""), int(item.weight or 1))
                    for item in items
                    if getattr(item.item, "name", "")
                ]
                log.debug("ride the tide: seeding from Last.fm top artists (%d)", len(top_artists))
            except Exception as e:
                log.debug("ride the tide: Last.fm top artists failed: %s", e)
        if not top_artists:
            return self._fallback_ride_the_tide(n, mode)

        # Build a mood tag profile from the user's top 3 artists
        seed_tags: set[str] = set()
        for artist_name, _ in top_artists[:3]:
            try:
                a = self._network.get_artist(artist_name)
                seed_tags.update(_artist_tags(a))
            except Exception:
                pass

        p = _MODE_PARAMS[mode]

        # Expand: for each top artist, get similar artists and their top tracks
        candidates: dict[tuple[str, str], float] = {}
        for artist_name, artist_plays in top_artists:
            # Penalise artists the user already listens to heavily
            familiarity_penalty = 1.0 / (1.0 + math.log1p(artist_plays / 10))
            try:
                a = self._network.get_artist(artist_name)
                for sim in a.get_similar(limit=p["artist_limit"]):
                    sim_name = getattr(sim.item, "name", "") or ""
                    artist_sim = float(sim.match) * familiarity_penalty
                    sim_tags = _artist_tags(sim.item)
                    tag_overlap = len(seed_tags & sim_tags)
                    boost = 1.0 + _TAG_BOOST * tag_overlap
                    try:
                        for tt in sim.item.get_top_tracks(limit=p["top_tracks"]):
                            t_name = getattr(tt.item, "title", "") or ""
                            if not t_name:
                                continue
                            key = (sim_name, t_name)
                            score = artist_sim * boost
                            if key not in candidates or candidates[key] < score:
                                candidates[key] = score
                    except Exception:
                        pass
            except Exception as e:
                log.debug("ride the tide: failed for artist %s: %s", artist_name, e)

        return self._score_and_resolve(
            candidates, seed_tags, n, mode, per_artist=_RIDE_TRACKS_PER_ARTIST
        )

    # ── Shared scoring + TIDAL resolution ────────────────────────────────

    def _score_and_resolve(
        self,
        candidates: dict[tuple[str, str], float],
        seed_tags: set[str],
        n: int,
        mode: DiscoveryMode = DiscoveryMode.BALANCED,
        per_artist: int | None = None,
    ) -> list:
        """Apply novelty weighting, sort, and resolve to TIDAL tracks. With
        per_artist, limit each artist to that many tracks and space them apart,
        going over the limit only if the list would come up short."""
        p = _MODE_PARAMS[mode]
        threshold = p["sim_threshold"]
        novelty_exp = p["novelty_mul"]
        scored = []
        for (a_name, t_name), sim_score in candidates.items():
            if sim_score < threshold:
                continue
            play_count = self._store.get_by_names(a_name, t_name)
            # novelty_exp > 1 penalises familiar tracks harder (Adventurous);
            # novelty_exp < 1 softens the penalty (Essential)
            score = sim_score * (_novelty(play_count) ** novelty_exp)
            scored.append((a_name, t_name, score))

        scored.sort(key=lambda x: -x[2])

        results: list[tuple[str, object]] = []
        counts: dict[str, int] = {}
        over_limit = []
        attempts = n + 20

        def resolve(a_name: str, t_name: str) -> None:
            nonlocal attempts
            attempts -= 1
            track = self._client.resolve_track(a_name, t_name)
            if track:
                results.append((a_name.lower(), track))
                counts[a_name.lower()] = counts.get(a_name.lower(), 0) + 1

        for a_name, t_name, _ in scored:
            if len(results) >= n or attempts <= 0:
                break
            if per_artist and counts.get(a_name.lower(), 0) >= per_artist:
                over_limit.append((a_name, t_name))
                continue
            resolve(a_name, t_name)
        for a_name, t_name in over_limit:
            if len(results) >= n or attempts <= 0:
                break
            resolve(a_name, t_name)

        if per_artist:
            return _space_artists(results)
        return [track for _, track in results]

    # ── Fallbacks (no Last.fm) ────────────────────────────────────────────

    def _fallback_track_radio(self, track, n: int) -> list:
        """Without Last.fm: return other tracks by the same artist, novelty-weighted."""
        artist = getattr(track, "artist", None)
        if not artist:
            return []
        try:
            albums = self._client.get_artist_albums(artist)
            all_tracks = []
            for album in albums[:5]:
                try:
                    all_tracks.extend(self._client.get_album_tracks(album))
                except Exception:
                    pass
            seed_title = getattr(track, "name", "").lower()
            candidates = [t for t in all_tracks if getattr(t, "name", "").lower() != seed_title]
            candidates.sort(
                key=lambda t: _novelty(self._store.get(t)),
                reverse=True,
            )
            return candidates[:n]
        except Exception as e:
            log.debug("fallback track radio failed: %s", e)
            return []

    def _fallback_ride_the_tide(self, n: int, mode: DiscoveryMode) -> list:
        """Without Last.fm: top tracks from artists TIDAL considers similar to
        your most-played ones. If that finds nothing, less-heard tracks from
        the most-played artists themselves; on a cold start, a shuffled sample
        of TIDAL favourites."""
        top_artists = self._store.top_artists(limit=10)
        if not top_artists:
            return self._fallback_from_favourites(n)
        return (
            self._tidal_similar_tracks(top_artists, n, mode)
            or self._less_heard_tracks(top_artists[:5], n)
        )

    def _find_tidal_artist(self, name: str):
        """The TIDAL artist called name, else the closest search result."""
        artists = self._client.search(name, limit=10).get("artists") or []
        for artist in artists:
            if (getattr(artist, "name", "") or "").lower() == name.lower():
                return artist
        return artists[0] if artists else None

    def _tidal_similar_tracks(
        self, top_artists: list[tuple[str, int]], n: int, mode: DiscoveryMode
    ) -> list:
        p = _MODE_PARAMS[mode]
        seeds = {name.lower() for name, _ in top_artists}

        # TIDAL ranks similar artists but gives no match value, so score by
        # rank. Artists similar to several of the seeds add up.
        scores: dict[int, float] = {}
        artists: dict[int, object] = {}
        for artist_name, artist_plays in top_artists:
            familiarity_penalty = 1.0 / (1.0 + math.log1p(artist_plays / 10))
            try:
                seed = self._find_tidal_artist(artist_name)
                if seed is None:
                    continue
                similar = self._client.get_similar_artists(seed)
            except Exception as e:
                log.debug("ride the tide: TIDAL similar failed for %s: %s", artist_name, e)
                continue
            if mode == DiscoveryMode.ADVENTUROUS:
                similar = similar[5:] or similar  # skip the obvious neighbours
            similar = similar[:p["artist_limit"]]
            for rank, artist in enumerate(similar):
                if (getattr(artist, "name", "") or "").lower() in seeds:
                    continue
                artists[artist.id] = artist
                scores[artist.id] = (
                    scores.get(artist.id, 0.0)
                    + familiarity_penalty * (1.0 - rank / len(similar))
                )

        # Each artist costs a request, so stop once there are twice as many
        # candidates as needed, which leaves novelty some room to choose.
        candidates: dict[int, tuple[object, float]] = {}
        for artist_id in sorted(scores, key=lambda i: -scores[i]):
            if len(candidates) >= n * 2:
                break
            try:
                tracks = self._client.get_artist_top_tracks(
                    artists[artist_id], limit=p["top_tracks"]
                )
            except Exception as e:
                log.debug("ride the tide: TIDAL top tracks failed: %s", e)
                continue
            for t in tracks:
                novelty = _novelty(self._store.get(t)) ** p["novelty_mul"]
                candidates.setdefault(t.id, (t, scores[artist_id] * novelty))

        picked, over_limit = [], []
        counts: dict[str, int] = {}
        for t, _ in sorted(candidates.values(), key=lambda c: -c[1]):
            artist = (getattr(getattr(t, "artist", None), "name", "") or "").lower()
            counts[artist] = counts.get(artist, 0) + 1
            within = counts[artist] <= _RIDE_TRACKS_PER_ARTIST
            (picked if within else over_limit).append((artist, t))
        return _space_artists((picked + over_limit)[:n])

    def _less_heard_tracks(self, top_artists: list[tuple[str, int]], n: int) -> list:
        results = []
        for artist_name, _ in top_artists:
            if len(results) >= n:
                break
            try:
                results_search = self._client.search(artist_name, limit=10)
                artists = results_search.get("artists") or []
                if not artists:
                    continue
                tidal_artist = artists[0]
                albums = self._client.get_artist_albums(tidal_artist)
                for album in albums[:3]:
                    try:
                        for t in self._client.get_album_tracks(album):
                            play_count = self._store.get(t)
                            results.append((t, _novelty(play_count)))
                    except Exception:
                        pass
            except Exception as e:
                log.debug("fallback ride the tide failed for %s: %s", artist_name, e)

        results.sort(key=lambda x: -x[1])
        return [t for t, _ in results[:n]]

    def _fallback_genre_playlist(self, genre: str, n: int) -> list:
        """Without Last.fm: TIDAL keyword search for the genre string."""
        try:
            results = self._client.search(genre, limit=50)
            return (results.get("tracks") or [])[:n]
        except Exception as e:
            log.debug("fallback genre playlist failed: %s", e)
            return []

    def _fallback_from_favourites(self, n: int) -> list:
        """Cold-start fallback: return a random sample of TIDAL favourites."""
        import random
        try:
            tracks = self._client.get_favorite_tracks()
            random.shuffle(tracks)
            return tracks[:n]
        except Exception as e:
            log.debug("fallback from favourites failed: %s", e)
            return []
