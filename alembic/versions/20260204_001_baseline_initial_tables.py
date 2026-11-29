"""Initial baseline migration - all existing tables

Revision ID: 001_baseline
Revises: 
Create Date: 2026-02-04

This migration represents the baseline state of the database.
It creates all tables if they don't exist (safe for existing databases).
"""
from typing import Sequence, Union

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy import inspect

# revision identifiers, used by Alembic.
revision: str = '001_baseline'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _is_offline() -> bool:
    try:
        return bool(context.is_offline_mode())
    except Exception:
        return False


def table_exists(conn, table_name):
    """Check if a table exists in the database.

    Uses the SQLAlchemy inspector rather than a raw information_schema query.
    information_schema is namespace-global, so querying it with no table_schema
    filter also sees same-named tables in other schemas: on a database whose
    search_path is not 'public', a foreign 'shipments' would make this report
    True and upgrade() would silently skip creating the real one while printing
    "shipments table already exists". The inspector resolves through the
    connection's own current schema, so it only ever sees what this connection
    can see - and this is the first revision that runs on the live database, so
    a wrong answer here is wrong for everything after it too.
    """
    if _is_offline():
        return False
    return bool(inspect(conn).has_table(table_name))


def column_exists(conn, table_name, column_name):
    """Check if a column exists in a table.

    False when the table does not exist at all, so callers can check a table and
    its columns independently without the inspector raising.
    """
    if _is_offline():
        return False
    if not inspect(conn).has_table(table_name):
        return False
    return any(column["name"] == column_name for column in inspect(conn).get_columns(table_name))


def upgrade() -> None:
    """Create all tables if they don't exist"""
    conn = op.get_bind()
    
    # ======== UPLOADED FILES TABLE ========
    if not table_exists(conn, 'uploaded_files'):
        op.create_table('uploaded_files',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('filename', sa.String(), nullable=True),
            sa.Column('upload_date', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_uploaded_files_id', 'uploaded_files', ['id'])
        op.create_index('ix_uploaded_files_filename', 'uploaded_files', ['filename'])
        print("[MIGRATION] Created uploaded_files table")
    else:
        print("[MIGRATION] uploaded_files table already exists")
    
    # ======== SHIPMENTS TABLE ========
    if not table_exists(conn, 'shipments'):
        op.create_table('shipments',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('file_id', sa.Integer(), nullable=True),
            sa.Column('الكود', sa.String(), nullable=True),
            sa.Column('التاريخ', sa.DateTime(), nullable=True),
            sa.Column('العميل', sa.String(), nullable=True),
            sa.Column('الفرع', sa.String(), nullable=True),
            sa.Column('الحالة', sa.String(), nullable=True),
            sa.Column('اسم الراسل', sa.String(), nullable=True),
            sa.Column('مدينة الراسل', sa.String(), nullable=True),
            sa.Column('المستلم', sa.String(), nullable=True),
            sa.Column('مدينة المستلم', sa.String(), nullable=True),
            sa.Column('منطقة المستلم', sa.String(), nullable=True),
            sa.Column('عنوان المستلم', sa.Text(), nullable=True),
            sa.Column('هاتف المستلم', sa.String(), nullable=True),
            sa.Column('موبايل المستلم', sa.String(), nullable=True),
            sa.Column('قيمة الطرد', sa.Float(), nullable=True),
            sa.Column('الرسوم', sa.Float(), nullable=True),
            sa.Column('صافي سعر الطرد', sa.Float(), nullable=True),
            sa.Column('القيمة الإجمالية', sa.Float(), nullable=True),
            sa.Column('نوع السعر', sa.String(), nullable=True),
            sa.Column('الوزن', sa.Float(), nullable=True),
            sa.Column('عدد القطع', sa.Integer(), nullable=True),
            sa.Column('الوصف', sa.Text(), nullable=True),
            sa.Column('ملاحظات', sa.Text(), nullable=True),
            sa.Column('is_deleted', sa.Boolean(), nullable=True, default=False),
            sa.Column('deleted_at', sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(['file_id'], ['uploaded_files.id']),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_shipments_id', 'shipments', ['id'])
        op.create_index('ix_shipments_code', 'shipments', ['الكود'])
        op.create_index('ix_shipments_is_deleted', 'shipments', ['is_deleted'])
        print("[MIGRATION] Created shipments table")
    else:
        print("[MIGRATION] shipments table already exists")
        # Add missing columns if needed
        if not column_exists(conn, 'shipments', 'is_deleted'):
            op.add_column('shipments', sa.Column('is_deleted', sa.Boolean(), default=False))
            print("[MIGRATION] Added is_deleted column to shipments")
        if not column_exists(conn, 'shipments', 'deleted_at'):
            op.add_column('shipments', sa.Column('deleted_at', sa.DateTime(), nullable=True))
            print("[MIGRATION] Added deleted_at column to shipments")
        if not column_exists(conn, 'shipments', 'نوع السعر'):
            op.add_column('shipments', sa.Column('نوع السعر', sa.String(), nullable=True))
            print("[MIGRATION] Added نوع السعر column to shipments")
    
    # ======== NOTES TABLE ========
    if not table_exists(conn, 'notes'):
        op.create_table('notes',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('title', sa.String(), nullable=False),
            sa.Column('content', sa.Text(), nullable=True),
            sa.Column('audio_data', sa.LargeBinary(), nullable=True),
            sa.Column('audio_duration', sa.Float(), nullable=True),
            sa.Column('note_type', sa.String(), default='text'),
            sa.Column('color', sa.String(), default='yellow'),
            sa.Column('is_favorite', sa.Boolean(), default=False),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.Column('updated_at', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_notes_id', 'notes', ['id'])
        op.create_index('ix_notes_is_favorite', 'notes', ['is_favorite'])
        op.create_index('ix_notes_note_type', 'notes', ['note_type'])
        print("[MIGRATION] Created notes table")
    else:
        print("[MIGRATION] notes table already exists")
    
    # ======== CONTENT ITEMS TABLE ========
    if not table_exists(conn, 'content_items'):
        op.create_table('content_items',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('date', sa.String(), nullable=False),
            sa.Column('title', sa.String(), nullable=False),
            sa.Column('content_type', sa.String(), default='video'),
            sa.Column('platforms', sa.String(), default='[]'),
            sa.Column('status', sa.String(), default='To Shoot'),
            sa.Column('visual_idea', sa.Text(), nullable=True),
            sa.Column('created_at', sa.DateTime(), nullable=True),
            sa.Column('updated_at', sa.DateTime(), nullable=True),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_content_items_id', 'content_items', ['id'])
        op.create_index('ix_content_items_date', 'content_items', ['date'])
        print("[MIGRATION] Created content_items table")
    else:
        print("[MIGRATION] content_items table already exists")
    
    # ======== PAYMENT FILES TABLE ========
    if not table_exists(conn, 'payment_files'):
        op.create_table('payment_files',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('filename', sa.String(), nullable=True),
            sa.Column('upload_date', sa.DateTime(), nullable=True),
            sa.Column('record_count', sa.Integer(), default=0),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_payment_files_id', 'payment_files', ['id'])
        op.create_index('ix_payment_files_filename', 'payment_files', ['filename'])
        print("[MIGRATION] Created payment_files table")
    else:
        print("[MIGRATION] payment_files table already exists")
    
    # ======== PAYMENT RECORDS TABLE ========
    if not table_exists(conn, 'payment_records'):
        op.create_table('payment_records',
            sa.Column('id', sa.Integer(), nullable=False),
            sa.Column('file_id', sa.Integer(), nullable=True),
            # All 48 payment columns
            sa.Column('المستحق', sa.Float(), nullable=True),
            sa.Column('الكود', sa.String(), nullable=True),
            sa.Column('التاريخ', sa.DateTime(), nullable=True),
            sa.Column('الحالة', sa.String(), nullable=True),
            sa.Column('الفرع', sa.String(), nullable=True),
            sa.Column('فرع المنشأ', sa.String(), nullable=True),
            sa.Column('الخدمة', sa.String(), nullable=True),
            sa.Column('اسم الراسل', sa.String(), nullable=True),
            sa.Column('مدينة الراسل', sa.String(), nullable=True),
            sa.Column('منطقة الراسل', sa.String(), nullable=True),
            sa.Column('الرمز البريدي للراسل', sa.String(), nullable=True),
            sa.Column('الرقم المرجعي', sa.String(), nullable=True),
            sa.Column('المستلم', sa.String(), nullable=True),
            sa.Column('مدينة المستلم', sa.String(), nullable=True),
            sa.Column('منطقة المستلم', sa.String(), nullable=True),
            sa.Column('عنوان المستلم', sa.Text(), nullable=True),
            sa.Column('الرمز البريدي للمستلم', sa.String(), nullable=True),
            sa.Column('هاتف المستلم', sa.String(), nullable=True),
            sa.Column('موبايل المستلم', sa.String(), nullable=True),
            sa.Column('الوصف', sa.Text(), nullable=True),
            sa.Column('الوزن', sa.Float(), nullable=True),
            sa.Column('عدد القطع', sa.Integer(), nullable=True),
            sa.Column('قيمة الطرد', sa.Float(), nullable=True),
            sa.Column('الرسوم', sa.Float(), nullable=True),
            sa.Column('صافي سعر الطرد', sa.Float(), nullable=True),
            sa.Column('القيمة الإجمالية', sa.Float(), nullable=True),
            sa.Column('قيمة التسليم', sa.Float(), nullable=True),
            sa.Column('الرسوم المحصلة', sa.Float(), nullable=True),
            sa.Column('الرسوم المستحقة', sa.Float(), nullable=True),
            sa.Column('نوع الدفع', sa.String(), nullable=True),
            sa.Column('نوع السعر', sa.String(), nullable=True),
            sa.Column('نوع التسليم', sa.String(), nullable=True),
            sa.Column('نوع المرتجع للراسل', sa.String(), nullable=True),
            sa.Column('مندوب الشحن', sa.String(), nullable=True),
            sa.Column('تم التحصيل', sa.String(), nullable=True),
            sa.Column('تم السداد للعميل', sa.String(), nullable=True),
            sa.Column('ملاحظات', sa.Text(), nullable=True),
            sa.Column('امكانية فتح الطرد', sa.String(), nullable=True),
            sa.Column('العميل', sa.String(), nullable=True),
            sa.Column('سبب الإرجاع', sa.String(), nullable=True),
            sa.Column('نوع الطلب', sa.String(), nullable=True),
            sa.Column('تاريخ التسليم/الإلغاء', sa.DateTime(), nullable=True),
            sa.Column('قيمة المرتجع', sa.Float(), nullable=True),
            sa.Column('عدد المحاولات', sa.Integer(), nullable=True),
            sa.Column('تاريخ التوصيل', sa.DateTime(), nullable=True),
            sa.Column('تم الإلغاء', sa.String(), nullable=True),
            sa.Column('تاريخ أخر حركة', sa.DateTime(), nullable=True),
            sa.Column('سداد مستحقات العملاء', sa.String(), nullable=True),
            sa.Column('is_deleted', sa.Boolean(), default=False),
            sa.Column('deleted_at', sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(['file_id'], ['payment_files.id']),
            sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_payment_records_id', 'payment_records', ['id'])
        op.create_index('ix_payment_records_code', 'payment_records', ['الكود'])
        op.create_index('ix_payment_records_is_deleted', 'payment_records', ['is_deleted'])
        print("[MIGRATION] Created payment_records table")
    else:
        print("[MIGRATION] payment_records table already exists")
        # Add missing columns if needed
        if not column_exists(conn, 'payment_records', 'is_deleted'):
            op.add_column('payment_records', sa.Column('is_deleted', sa.Boolean(), default=False))
            print("[MIGRATION] Added is_deleted column to payment_records")
        if not column_exists(conn, 'payment_records', 'deleted_at'):
            op.add_column('payment_records', sa.Column('deleted_at', sa.DateTime(), nullable=True))
            print("[MIGRATION] Added deleted_at column to payment_records")
    
    print("[MIGRATION] Baseline migration complete!")


def downgrade() -> None:
    """
    We don't support downgrading the baseline migration
    as it would destroy all data.
    """
    raise NotImplementedError("001_baseline cannot be automatically downgraded")
