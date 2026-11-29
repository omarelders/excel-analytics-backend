"""Audit hardening: missing indexes, NOT NULL soft-delete, partial unique code, owner_id, and NUMERIC monetary columns

Revision ID: 004_audit_hardening_and_indexes
Revises: 003_formula_cogs_tables
Create Date: 2026-11-27

"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect

# revision identifiers, used by Alembic.
revision: str = '004_audit_hardening_and_indexes'
down_revision: Union[str, None] = '003_formula_cogs_tables'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

MISSING_INDEXES = (
    ('ix_payment_records_file_id', 'payment_records', ['file_id']),
    ('ix_payment_records_status', 'payment_records', ['الحالة']),
    ('ix_payment_records_reference_number', 'payment_records', ['الرقم المرجعي']),
    ('ix_shipments_file_id', 'shipments', ['file_id']),
    ('ix_shipments_date', 'shipments', ['التاريخ']),
    ('ix_shipments_client', 'shipments', ['العميل']),
    ('ix_shipments_status', 'shipments', ['الحالة']),
    ('ix_user_sessions_user_id', 'user_sessions', ['user_id']),
)

SHIPMENT_MONETARY_COLS = (
    'قيمة الطرد',
    'الرسوم',
    'صافي سعر الطرد',
    'القيمة الإجمالية',
)

PAYMENT_MONETARY_COLS = (
    'المستحق',
    'قيمة الطرد',
    'الرسوم',
    'صافي سعر الطرد',
    'القيمة الإجمالية',
    'قيمة التسليم',
    'الرسوم المحصلة',
    'الرسوم المستحقة',
    'قيمة المرتجع',
)


def _is_offline() -> bool:
    try:
        return bool(context.is_offline_mode())
    except Exception:
        return False


def table_exists(conn, table_name: str) -> bool:
    if _is_offline():
        return True
    return bool(inspect(conn).has_table(table_name))


def column_exists(conn, table_name: str, column_name: str) -> bool:
    if _is_offline():
        return False
    if not inspect(conn).has_table(table_name):
        return False
    return any(col['name'] == column_name for col in inspect(conn).get_columns(table_name))


def index_exists(conn, table_name: str, index_name: str) -> bool:
    if _is_offline():
        return False
    if not inspect(conn).has_table(table_name):
        return False
    return any(idx['name'] == index_name for idx in inspect(conn).get_indexes(table_name))


def index_columns_covered(conn, table_name: str, columns: list[str]) -> bool:
    """True when any existing index on table_name already indexes the exact same columns."""
    if _is_offline():
        return False
    if not inspect(conn).has_table(table_name):
        return False
    target = list(columns)
    return any(
        list(idx.get('column_names') or []) == target
        for idx in inspect(conn).get_indexes(table_name)
    )


def upgrade() -> None:
    conn = op.get_bind()
    dialect = conn.dialect.name
    offline = _is_offline()

    # 1. Create missing query & foreign-key indexes (skipping if name OR exact column list is already indexed)
    for index_name, table_name, columns in MISSING_INDEXES:
        if (
            table_exists(conn, table_name)
            and not index_exists(conn, table_name, index_name)
            and not index_columns_covered(conn, table_name, columns)
        ):
            op.create_index(index_name, table_name, columns, if_not_exists=True)

    # 2. Backfill NULL is_deleted rows and enforce NOT NULL DEFAULT FALSE
    for table_name in ('shipments', 'payment_records'):
        if not table_exists(conn, table_name):
            continue
        op.execute(sa.text(f"UPDATE {table_name} SET is_deleted = FALSE WHERE is_deleted IS NULL"))
        if dialect == 'postgresql':
            op.alter_column(
                table_name,
                'is_deleted',
                existing_type=sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        elif not offline:
            with op.batch_alter_table(table_name) as batch_op:
                batch_op.alter_column(
                    'is_deleted',
                    existing_type=sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                )

    # 3. Partial unique index on active shipment codes (soft-deleting pre-existing duplicates first)
    if table_exists(conn, 'shipments'):
        if not offline:
            op.execute(sa.text(
                'UPDATE shipments '
                'SET is_deleted = TRUE, deleted_at = COALESCE(deleted_at, CURRENT_TIMESTAMP) '
                'WHERE is_deleted = FALSE AND "الكود" IS NOT NULL '
                'AND id NOT IN ('
                '  SELECT MAX(id) FROM shipments '
                '  WHERE is_deleted = FALSE AND "الكود" IS NOT NULL '
                '  GROUP BY "الكود"'
                ')'
            ))
        if dialect == 'postgresql':
            op.execute(sa.text(
                'CREATE UNIQUE INDEX IF NOT EXISTS uq_shipments_active_code '
                'ON shipments ("الكود") WHERE is_deleted IS FALSE'
            ))
        else:
            op.execute(sa.text(
                'CREATE UNIQUE INDEX IF NOT EXISTS uq_shipments_active_code '
                'ON shipments ("الكود") WHERE is_deleted = 0'
            ))

    # 4. Add nullable owner_id (+ FK + index) to notes and content_items
    for table_name in ('notes', 'content_items'):
        if not table_exists(conn, table_name):
            continue
        fk_name = f'fk_{table_name}_owner_id_users'
        idx_name = f'ix_{table_name}_owner_id'
        if not column_exists(conn, table_name, 'owner_id'):
            if dialect == 'postgresql':
                op.add_column(table_name, sa.Column('owner_id', sa.Integer(), nullable=True))
                op.create_foreign_key(
                    fk_name,
                    table_name,
                    'users',
                    ['owner_id'],
                    ['id'],
                    ondelete='CASCADE',
                )
            elif offline:
                op.execute(sa.text(
                    f'ALTER TABLE {table_name} ADD COLUMN owner_id INTEGER REFERENCES users (id) ON DELETE CASCADE'
                ))
            else:
                with op.batch_alter_table(table_name) as batch_op:
                    batch_op.add_column(sa.Column('owner_id', sa.Integer(), nullable=True))
                    batch_op.create_foreign_key(
                        fk_name,
                        'users',
                        ['owner_id'],
                        ['id'],
                        ondelete='CASCADE',
                    )
        if not index_exists(conn, table_name, idx_name):
            op.create_index(idx_name, table_name, ['owner_id'], if_not_exists=True)

    # 5. Convert PostgreSQL monetary DOUBLE PRECISION columns to NUMERIC(12, 2)
    if dialect == 'postgresql':
        for table_name, columns in (
            ('shipments', SHIPMENT_MONETARY_COLS),
            ('payment_records', PAYMENT_MONETARY_COLS),
        ):
            if not table_exists(conn, table_name):
                continue
            for col_name in columns:
                if offline or column_exists(conn, table_name, col_name):
                    op.execute(sa.text(
                        f'ALTER TABLE {table_name} '
                        f'ALTER COLUMN "{col_name}" TYPE NUMERIC(12, 2) '
                        f'USING ROUND(("{col_name}")::numeric, 2)'
                    ))


def downgrade() -> None:
    conn = op.get_bind()
    dialect = conn.dialect.name
    offline = _is_offline()

    # 5. Revert PostgreSQL monetary NUMERIC(12, 2) columns back to DOUBLE PRECISION
    if dialect == 'postgresql':
        for table_name, columns in (
            ('payment_records', PAYMENT_MONETARY_COLS),
            ('shipments', SHIPMENT_MONETARY_COLS),
        ):
            if not table_exists(conn, table_name):
                continue
            for col_name in columns:
                if offline or column_exists(conn, table_name, col_name):
                    op.execute(sa.text(
                        f'ALTER TABLE {table_name} '
                        f'ALTER COLUMN "{col_name}" TYPE DOUBLE PRECISION '
                        f'USING ("{col_name}")::double precision'
                    ))

    # 4. Drop owner_id indexes, foreign keys, and columns from content_items and notes
    for table_name in ('content_items', 'notes'):
        if not table_exists(conn, table_name):
            continue
        fk_name = f'fk_{table_name}_owner_id_users'
        idx_name = f'ix_{table_name}_owner_id'
        if offline or index_exists(conn, table_name, idx_name):
            op.drop_index(idx_name, table_name=table_name, if_exists=True)
        if offline or column_exists(conn, table_name, 'owner_id'):
            if dialect == 'postgresql':
                op.execute(sa.text(f'ALTER TABLE {table_name} DROP CONSTRAINT IF EXISTS {fk_name}'))
                op.drop_column(table_name, 'owner_id')
            elif offline:
                op.drop_column(table_name, 'owner_id')
            else:
                with op.batch_alter_table(table_name) as batch_op:
                    batch_op.drop_constraint(fk_name, type_='foreignkey')
                    batch_op.drop_column('owner_id')

    # 3. Drop partial unique active shipment code index
    if table_exists(conn, 'shipments'):
        op.execute(sa.text('DROP INDEX IF EXISTS uq_shipments_active_code'))

    # 2. Relax is_deleted nullability back to nullable=True
    for table_name in ('payment_records', 'shipments'):
        if not table_exists(conn, table_name):
            continue
        if dialect == 'postgresql':
            op.alter_column(
                table_name,
                'is_deleted',
                existing_type=sa.Boolean(),
                nullable=True,
                server_default=None,
            )
        elif not offline:
            with op.batch_alter_table(table_name) as batch_op:
                batch_op.alter_column(
                    'is_deleted',
                    existing_type=sa.Boolean(),
                    nullable=True,
                    server_default=None,
                )

    # 1. Drop added indexes
    for index_name, table_name, _columns in reversed(MISSING_INDEXES):
        if table_exists(conn, table_name) and (offline or index_exists(conn, table_name, index_name)):
            op.drop_index(index_name, table_name=table_name, if_exists=True)
