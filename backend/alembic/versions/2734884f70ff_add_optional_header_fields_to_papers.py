"""add optional header fields to papers

Revision ID: 2734884f70ff
Revises: 1f72cb9b5c22
Create Date: 2026-12-08 11:33:14.132069

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '2734884f70ff'
down_revision: Union[str, Sequence[str], None] = '1f72cb9b5c22'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.add_column(sa.Column('subject_code', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('exam_date', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('class_division', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('institution', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table('papers', schema=None) as batch_op:
        batch_op.drop_column('institution')
        batch_op.drop_column('class_division')
        batch_op.drop_column('exam_date')
        batch_op.drop_column('subject_code')
