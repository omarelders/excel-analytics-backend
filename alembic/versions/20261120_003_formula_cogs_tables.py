"""Add Formula COGS calculator input tables and Postgres RLS policies

Revision ID: 003_formula_cogs_tables
Revises: 002_user_roles_and_auth
Create Date: 2026-11-20

"""
from typing import Sequence, Union
from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect, text

# revision identifiers, used by Alembic.
revision: str = '003_formula_cogs_tables'
down_revision: Union[str, None] = '002_user_roles_and_auth'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

FORMULA_COGS_TABLES = (
    'materials',
    'material_prices',
    'products',
    'product_costs',
    'formula_versions',
    'formula_rows',
)


def _is_offline() -> bool:
    try:
        return bool(context.is_offline_mode())
    except Exception:
        return False


def table_exists(conn, table_name: str) -> bool:
    """Resolve table presence through the active connection's schema."""
    if _is_offline():
        return False
    return bool(inspect(conn).has_table(table_name))


def rls_statements_for_table(table_name: str) -> list[str]:
    """Build Postgres Row-Level Security statements isolating rows by owner_id."""
    policy = f"{table_name}_owner_isolation"
    predicate = "owner_id = NULLIF(current_setting('app.current_user_id', true), '')::integer"
    return [
        f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {policy} ON {table_name}",
        f"CREATE POLICY {policy} ON {table_name} USING ({predicate}) WITH CHECK ({predicate})",
    ]


def upgrade() -> None:
    conn = op.get_bind()

    if not table_exists(conn, 'materials'):
        op.create_table(
            'materials',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('name', sa.String(length=255), nullable=False),
            sa.Column('unit', sa.String(length=16), nullable=False),
            sa.Column('density', sa.Numeric(12, 4), nullable=False),
            sa.Column('supplier', sa.String(length=255), nullable=True),
            sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_materials'),
            sa.CheckConstraint("unit IN ('g', 'ml')", name='ck_materials_unit'),
            sa.CheckConstraint('density > 0', name='ck_materials_density_positive'),
        )
        op.create_index('ix_materials_owner_id', 'materials', ['owner_id'])

    if not table_exists(conn, 'material_prices'):
        op.create_table(
            'material_prices',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('material_id', sa.String(length=128), nullable=False),
            sa.Column('pack_qty', sa.Numeric(12, 4), nullable=False),
            sa.Column('pack_price', sa.Numeric(12, 4), nullable=False),
            sa.Column('effective_from', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('note', sa.Text(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_material_prices'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'material_id'],
                ['materials.owner_id', 'materials.id'],
                ondelete='CASCADE',
                name='fk_material_prices_material',
            ),
            sa.CheckConstraint('pack_qty >= 0', name='ck_material_prices_pack_qty_nonneg'),
            sa.CheckConstraint('pack_price >= 0', name='ck_material_prices_pack_price_nonneg'),
        )
        op.create_index('ix_material_prices_lookup', 'material_prices', ['owner_id', 'material_id', 'effective_from'])

    if not table_exists(conn, 'products'):
        op.create_table(
            'products',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('name', sa.String(length=255), nullable=False),
            sa.Column('sell_unit', sa.String(length=16), nullable=False),
            sa.Column('fill_amount', sa.Numeric(12, 4), nullable=False),
            sa.Column('measured_fill_g', sa.Numeric(12, 4), nullable=True),
            sa.Column('selling_price', sa.Numeric(12, 4), nullable=False, server_default='0'),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_products'),
            sa.CheckConstraint("sell_unit IN ('g', 'ml')", name='ck_products_sell_unit'),
            sa.CheckConstraint('fill_amount >= 0', name='ck_products_fill_amount_nonneg'),
            sa.CheckConstraint(
                'measured_fill_g IS NULL OR measured_fill_g >= 0',
                name='ck_products_measured_fill_g_nonneg',
            ),
            sa.CheckConstraint('selling_price >= 0', name='ck_products_selling_price_nonneg'),
        )
        op.create_index('ix_products_owner_id', 'products', ['owner_id'])

    if not table_exists(conn, 'product_costs'):
        op.create_table(
            'product_costs',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('product_id', sa.String(length=128), nullable=False),
            sa.Column('label', sa.String(length=128), nullable=False),
            sa.Column('amount_per_piece', sa.Numeric(12, 4), nullable=False),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_product_costs'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'product_id'],
                ['products.owner_id', 'products.id'],
                ondelete='CASCADE',
                name='fk_product_costs_product',
            ),
            sa.UniqueConstraint('owner_id', 'product_id', 'label', name='uq_product_costs_owner_product_label'),
            sa.CheckConstraint('amount_per_piece >= 0', name='ck_product_costs_amount_nonneg'),
        )

    if not table_exists(conn, 'formula_versions'):
        op.create_table(
            'formula_versions',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('product_id', sa.String(length=128), nullable=False),
            sa.Column('version_no', sa.Integer(), nullable=False, server_default='1'),
            sa.Column('status', sa.String(length=32), nullable=False, server_default='draft'),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_formula_versions'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'product_id'],
                ['products.owner_id', 'products.id'],
                ondelete='CASCADE',
                name='fk_formula_versions_product',
            ),
            sa.UniqueConstraint('owner_id', 'product_id', 'version_no', name='uq_formula_versions_owner_product_ver'),
            sa.CheckConstraint('version_no >= 1', name='ck_formula_versions_version_no_positive'),
        )

    if not table_exists(conn, 'formula_rows'):
        op.create_table(
            'formula_rows',
            sa.Column('owner_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='CASCADE'), nullable=False),
            sa.Column('id', sa.String(length=128), nullable=False),
            sa.Column('formula_version_id', sa.String(length=128), nullable=False),
            sa.Column('material_id', sa.String(length=128), nullable=False),
            sa.Column('phase', sa.String(length=128), nullable=False, server_default='Active'),
            sa.Column('pct', sa.Numeric(7, 4), nullable=False),
            sa.Column('is_trace', sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column('note', sa.Text(), nullable=True),
            sa.Column('sort_order', sa.Integer(), nullable=False, server_default='0'),
            sa.Column('created_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
            sa.PrimaryKeyConstraint('owner_id', 'id', name='pk_formula_rows'),
            sa.ForeignKeyConstraint(
                ['owner_id', 'formula_version_id'],
                ['formula_versions.owner_id', 'formula_versions.id'],
                ondelete='CASCADE',
                name='fk_formula_rows_version',
            ),
            sa.ForeignKeyConstraint(
                ['owner_id', 'material_id'],
                ['materials.owner_id', 'materials.id'],
                ondelete='RESTRICT',
                name='fk_formula_rows_material',
            ),
            sa.CheckConstraint('pct >= 0 AND pct <= 100', name='ck_formula_rows_pct_range'),
            sa.CheckConstraint('sort_order >= 0', name='ck_formula_rows_sort_order_nonneg'),
        )
        op.create_index(
            'ix_formula_rows_version_order',
            'formula_rows',
            ['owner_id', 'formula_version_id', 'sort_order'],
        )

    if conn.dialect.name == 'postgresql':
        for table_name in FORMULA_COGS_TABLES:
            for stmt in rls_statements_for_table(table_name):
                op.execute(text(stmt))


def downgrade() -> None:
    conn = op.get_bind()
    for table_name in reversed(FORMULA_COGS_TABLES):
        if _is_offline() or table_exists(conn, table_name):
            op.drop_table(table_name)
