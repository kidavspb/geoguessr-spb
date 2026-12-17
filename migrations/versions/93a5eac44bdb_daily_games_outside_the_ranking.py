"""Игры с заменой показанного места вне зачёта вызова дня

Revision ID: 93a5eac44bdb
Revises: eea6d96ce6f6
Create Date: 2026-12-17 18:57:55.117708

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '93a5eac44bdb'
down_revision = 'eea6d96ce6f6'
branch_labels = None
depends_on = None


def upgrade():
    # Повтор после прерванного ADD COLUMN безопасен для данных. Старые игры
    # и INSERT ещё работающего старого кода по умолчанию остаются в зачёте.
    columns = sa.inspect(op.get_bind()).get_columns('game_sessions')
    if not any(column['name'] == 'daily_unranked' for column in columns):
        op.add_column('game_sessions', sa.Column(
            'daily_unranked', sa.Boolean(), server_default=sa.false(), nullable=False,
        ))


def downgrade():
    with op.batch_alter_table('game_sessions', schema=None) as batch_op:
        batch_op.drop_column('daily_unranked')
