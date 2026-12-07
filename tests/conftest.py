"""Shared pytest fixtures for FoodoraX automated tests."""

import pytest

from app import create_app
from database import db as _db


@pytest.fixture()
def app():
    """Create a fresh Flask app backed by an in-memory SQLite database."""
    flask_app = create_app("testing")
    with flask_app.app_context():
        _db.create_all()
        yield flask_app
        _db.session.remove()
        _db.drop_all()


@pytest.fixture()
def db_session(app):
    """Provide the active SQLAlchemy session for database tests."""
    return _db.session


@pytest.fixture()
def client(app):
    """Provide a Flask test client."""
    return app.test_client()
