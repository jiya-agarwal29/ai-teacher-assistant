"""add wait_resume_at and generation_started_at to papers

Revision ID: 16947053af3a
Revises: e1a67dddcb1d
Create Date: 2026-12-07 14:32:46.137260

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '16947053af3a'
down_revision: Union[str, Sequence[str], None] = 'e1a67dddcb1d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.add_column(sa.Column('wait_resume_at', sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column('generation_started_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.drop_column('generation_started_at')
        batch_op.drop_column('wait_resume_at')
