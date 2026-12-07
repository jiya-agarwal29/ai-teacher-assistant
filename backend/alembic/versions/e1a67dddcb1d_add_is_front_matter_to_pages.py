"""add is_front_matter to pages

Revision ID: e1a67dddcb1d
Revises: 45597e1a9013
Create Date: 2026-12-07 12:42:16.412748

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e1a67dddcb1d'
down_revision: Union[str, Sequence[str], None] = '45597e1a9013'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('pages', schema=None) as batch_op:
        batch_op.add_column(sa.Column(
            'is_front_matter', sa.Boolean(), nullable=False, server_default=sa.false()
        ))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('pages', schema=None) as batch_op:
        batch_op.drop_column('is_front_matter')
