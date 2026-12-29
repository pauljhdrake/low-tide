"""Orbit and Listening Journey, mounted in a minimal app."""
from __future__ import annotations

import asyncio
import types

import pytest
from textual.app import App
from textual.widgets import Label

from lowtide.screens.journey import JourneyScreen
from lowtide.screens.orbit import OrbitScreen
from lowtide.widgets.orbit import OrbitNode

NS = types.SimpleNamespace


def _run(screen, check, **attrs):
    class Host(App):
        def compose(self):
            yield screen

    async def go():
        app = Host()
        for name, value in attrs.items():
            setattr(app, name, value)
        async with app.run_test(size=(120, 40)) as pilot:
            for _ in range(3):
                await app.workers.wait_for_complete()
                await pilot.pause()
            check(app)

    asyncio.run(go())


def _text(app, selector):
    return str(app.query_one(selector, Label).render())


@pytest.mark.parametrize("from_lastfm", [True, False])
def test_orbit_shows_percentages_only_for_lastfm(from_lastfm):
    def check(app):
        assert ("TIDAL" in _text(app, "#orbit-status")) is not from_lastfm
        node = OrbitNode(name="Near", match=0.42, plays=None)
        app.query_one(OrbitScreen).on_orbit_selected(NS(node=node))
        assert ("42% similar" in _text(app, "#orbit-info")) is from_lastfm

    _run(OrbitScreen("Seed"), check,
         recommender=NS(uses_lastfm=lambda: from_lastfm,
                        similar_artists=lambda name, mode: [("Near", 0.42)]),
         _play_count_store=NS(artist_plays=dict))


@pytest.mark.parametrize("needs_pro", [True, False])
@pytest.mark.parametrize("saved", [[], [("A", 1764579600)]])
def test_journey_only_syncs_when_lastfm_allows_it(needs_pro, saved):
    synced = []

    def sync(*args, **kwargs):
        synced.append(True)
        return 0

    def check(app):
        note = app.query_one("#journey-note", Label)
        assert note.display is needs_pro
        assert bool(synced) is not needs_pro
        if needs_pro:
            assert ("Dec 2025" in _text(app, "#journey-note")) is bool(saved)

    _run(JourneyScreen(), check,
         recommender=NS(has_lastfm=True, _network=None, lastfm_needs_pro=lambda: needs_pro),
         client=NS(config={"lastfm": {"username": "me"}}),
         _scrobble_store=NS(is_empty=not saved, scrobbles=saved, sync=sync))
