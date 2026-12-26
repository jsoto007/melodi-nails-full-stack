"""Let a service be deleted while booking drafts still refer to it.

Revision ID: f1a7c3d9e2b4
Revises: c2d9e4a1f7b3
Create Date: 2026-12-26 00:00:00.000000
"""

import sqlalchemy as sa
from alembic import op

revision = "f1a7c3d9e2b4"
down_revision = "c2d9e4a1f7b3"
branch_labels = None
depends_on = None

TABLE = "booking_drafts"
# SQLite leaves the constraint unnamed; batch mode needs a name to drop it by.
NAMING = {"fk": "%(table_name)s_%(column_0_name)s_fkey"}


def _foreign_key_name():
    for key in sa.inspect(op.get_bind()).get_foreign_keys(TABLE):
        if key["constrained_columns"] == ["session_option_id"]:
            return key["name"] or "booking_drafts_session_option_id_fkey"
    return None


def _replace_foreign_key(*, nullable, ondelete):
    name = _foreign_key_name()
    with op.batch_alter_table(TABLE, naming_convention=NAMING) as batch:
        batch.alter_column("session_option_id", existing_type=sa.Integer(), nullable=nullable)
        if name:
            batch.drop_constraint(name, type_="foreignkey")
        batch.create_foreign_key(
            "booking_drafts_session_option_id_fkey",
            "session_options",
            ["session_option_id"],
            ["id"],
            ondelete=ondelete,
        )


def upgrade():
    _replace_foreign_key(nullable=True, ondelete="SET NULL")


def downgrade():
    op.execute("DELETE FROM booking_drafts WHERE session_option_id IS NULL")
    _replace_foreign_key(nullable=False, ondelete=None)
