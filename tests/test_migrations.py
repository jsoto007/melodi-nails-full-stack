"""The database can be created from nothing and moved between the last two versions."""
import pytest
from flask_migrate import downgrade, upgrade
from helpers import make_service
from sqlalchemy import inspect, text

from app import MIGRATIONS_DIR
from app.config import db


def _service_column():
    db.session.remove()
    inspector = inspect(db.engine)
    column = next(c for c in inspector.get_columns("booking_drafts") if c["name"] == "session_option_id")
    keys = [k for k in inspector.get_foreign_keys("booking_drafts") if k["constrained_columns"] == ["session_option_id"]]
    assert len(keys) == 1
    return column["nullable"], keys[0]["options"].get("ondelete")


@pytest.fixture()
def empty_app(api_app):
    db.drop_all()
    yield api_app
    db.session.remove()
    with db.engine.begin() as connection:
        connection.execute(text("DROP TABLE IF EXISTS alembic_version"))


def test_new_database_then_down_and_up(empty_app):
    created = empty_app.test_cli_runner().invoke(args=["init-db"])
    assert created.exit_code == 0, created.output
    assert "already has tables" in empty_app.test_cli_runner().invoke(args=["init-db"]).output

    assert _service_column() == (True, "SET NULL")
    downgrade(directory=MIGRATIONS_DIR)
    assert _service_column()[0] is False
    make_service()  # the table is usable in between
    upgrade(directory=MIGRATIONS_DIR)
    assert _service_column() == (True, "SET NULL")
