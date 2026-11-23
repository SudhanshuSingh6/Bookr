"""enable btree_gist extension

btree_gist lets a GiST index compare plain equality (screen_id WITH =) alongside
range overlap (tstzrange(...) WITH &&). The shows table needs both in one
EXCLUDE constraint so the database itself rejects overlapping shows on a screen
(added in sub-phase 1.5).

Revision ID: 38a8deb67f3d
Revises:
Create Date: 2026-11-23 14:09:12.552224
"""

from collections.abc import Sequence

from alembic import op

revision: str = "38a8deb67f3d"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS btree_gist")


def downgrade() -> None:
    op.execute("DROP EXTENSION IF EXISTS btree_gist")
