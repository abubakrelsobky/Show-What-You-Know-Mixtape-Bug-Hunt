"""
tests/test_notifications.py — Mixtape

Tests for notification creation on song interactions.

Regression coverage for Issue #4: rating a song must notify the song's
original sharer, mirroring the existing add_to_playlist behavior. Before
the fix, rate_song saved the rating but never created a notification, so
the assertions below (delta == 1, type == "song_rated") would fail.
"""

import pytest
from app import create_app, db
from models import User, Song
from services.notification_service import rate_song, get_notifications


@pytest.fixture
def app():
    app = create_app({"TESTING": True, "SQLALCHEMY_DATABASE_URI": "sqlite:///:memory:"})
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


@pytest.fixture
def data(app):
    """A sharer who owns a song, and a separate rater."""
    with app.app_context():
        sharer = User(username="sharer", email="sharer@example.com")
        rater = User(username="rater", email="rater@example.com")
        db.session.add_all([sharer, rater])
        db.session.flush()

        song = Song(
            title="Crown Heights Anthem", artist="Borough Kings",
            genre="rap", shared_by=sharer.id,
        )
        db.session.add(song)
        db.session.commit()
        yield {"sharer": sharer, "rater": rater, "song": song}


def test_rating_a_song_notifies_the_sharer(app, data):
    """Rating another user's song creates a 'song_rated' notification for the sharer."""
    with app.app_context():
        sharer_id = data["sharer"].id
        rater_id = data["rater"].id
        song_id = data["song"].id

        before = len(get_notifications(sharer_id))
        rate_song(rater_id, song_id, 5)
        after = get_notifications(sharer_id)

        assert len(after) == before + 1  # Bug caused delta to be 0
        assert after[0]["type"] == "song_rated"
        assert "rater" in after[0]["body"]


def test_rating_your_own_song_does_not_notify(app, data):
    """A user rating their own shared song should not notify themselves."""
    with app.app_context():
        sharer_id = data["sharer"].id
        song_id = data["song"].id

        before = len(get_notifications(sharer_id))
        rate_song(sharer_id, song_id, 4)
        after = get_notifications(sharer_id)

        assert len(after) == before  # No self-notification


def test_updating_a_rating_still_notifies(app, data):
    """Re-rating (updating the score) also notifies the sharer."""
    with app.app_context():
        sharer_id = data["sharer"].id
        rater_id = data["rater"].id
        song_id = data["song"].id

        rate_song(rater_id, song_id, 3)
        count_after_first = len(get_notifications(sharer_id))
        rate_song(rater_id, song_id, 5)  # update, not insert
        count_after_update = len(get_notifications(sharer_id))

        assert count_after_first == 1
        assert count_after_update == 2
