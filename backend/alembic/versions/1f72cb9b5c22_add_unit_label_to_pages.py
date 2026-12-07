"""add unit_label to pages

Revision ID: 1f72cb9b5c22
Revises: 16947053af3a
Create Date: 2026-12-07 18:49:56.103973

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '1f72cb9b5c22'
down_revision: Union[str, Sequence[str], None] = '16947053af3a'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('pages', schema=None) as batch_op:
        batch_op.add_column(sa.Column('unit_label', sa.String(length=50), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('pages', schema=None) as batch_op:
        batch_op.drop_column('unit_label')
