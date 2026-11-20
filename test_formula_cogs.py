"""Database schema, migration, constraint, and RLS tests for Formula COGS persistence."""
import importlib.util
import os
import pytest
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

from database import (
    Base,
    User,
    FormulaMaterial,
    FormulaMaterialPrice,
    FormulaProduct,
    FormulaProductCost,
    FormulaVersion,
    FormulaRow,
)

REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def _load_migration_003():
    path = os.path.join(REPO_ROOT, "alembic", "versions", "20261120_003_formula_cogs_tables.py")
    spec = importlib.util.spec_from_file_location("migration_003_under_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_003_upgrade_idempotent_and_downgrade(tmp_path):
    migration = _load_migration_003()
    db_file = tmp_path / "mig003.sqlite3"
    engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT)"))

        # First upgrade creates all 6 tables
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                migration.upgrade()

        with engine.connect() as conn:
            tables = set(inspect(conn).get_table_names())
            assert set(migration.FORMULA_COGS_TABLES).issubset(tables)

            # Verify no derived totals columns exist on any formula table
            forbidden_derived = {"cost_per_unit", "total_unit_cogs", "formula_cost_per_piece", "row_cost"}
            for table_name in migration.FORMULA_COGS_TABLES:
                cols = {c["name"] for c in inspect(conn).get_columns(table_name)}
                assert "owner_id" in cols
                assert "created_at" in cols
                assert "updated_at" in cols
                assert cols.isdisjoint(forbidden_derived), f"Unexpected derived column in {table_name}: {cols}"

        # Second upgrade is idempotent
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                migration.upgrade()

        # Downgrade drops all 6 tables cleanly
        with engine.begin() as conn:
            ctx = MigrationContext.configure(conn)
            with Operations.context(ctx):
                migration.downgrade()

        with engine.connect() as conn:
            tables_after = set(inspect(conn).get_table_names())
            assert tables_after.isdisjoint(set(migration.FORMULA_COGS_TABLES))
            assert "users" in tables_after
    finally:
        engine.dispose()


def test_migration_003_rls_statements_cover_all_six_tables():
    migration = _load_migration_003()
    expected = {
        "materials",
        "material_prices",
        "products",
        "product_costs",
        "formula_versions",
        "formula_rows",
    }
    assert set(migration.FORMULA_COGS_TABLES) == expected
    for table_name in expected:
        stmts = migration.rls_statements_for_table(table_name)
        joined = "\n".join(stmts)
        assert f"ALTER TABLE {table_name} ENABLE ROW LEVEL SECURITY" in joined
        assert f"ALTER TABLE {table_name} FORCE ROW LEVEL SECURITY" in joined
        assert "owner_id =" in joined
        assert "app.current_user_id" in joined


def _make_sqlite_fk_session(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'constraints.sqlite3').as_posix()}")

    @event.listens_for(engine, "connect")
    def _enable_sqlite_fks(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = Session()
    session.add(User(id=1, username="alice", password_hash="x"))
    session.commit()
    return engine, session


def test_formula_cogs_check_constraints_reject_invalid_values(tmp_path):
    engine, session = _make_sqlite_fk_session(tmp_path)
    try:
        # Valid seed (flush parents before child formula_versions)
        session.add(FormulaMaterial(owner_id=1, id="water", name="Water", unit="ml", density=1.0))
        session.add(FormulaProduct(owner_id=1, id="splash", name="Splash", sell_unit="ml", fill_amount=200))
        session.flush()
        session.add(FormulaVersion(owner_id=1, id="splash:v1", product_id="splash", version_no=1, status="draft"))
        session.commit()

        bad_cases = [
            FormulaMaterial(owner_id=1, id="bad_den", name="Bad", unit="g", density=0),
            FormulaMaterial(owner_id=1, id="bad_unit", name="Bad", unit="kg", density=1.0),
            FormulaMaterialPrice(owner_id=1, id="p1", material_id="water", pack_qty=-1, pack_price=10),
            FormulaMaterialPrice(owner_id=1, id="p2", material_id="water", pack_qty=100, pack_price=-5),
            FormulaProduct(owner_id=1, id="p_neg_fill", name="Bad", sell_unit="g", fill_amount=-1),
            FormulaProduct(
                owner_id=1, id="p_neg_meas", name="Bad", sell_unit="ml", fill_amount=100, measured_fill_g=-2
            ),
            FormulaProduct(
                owner_id=1, id="p_neg_sell", name="Bad", sell_unit="g", fill_amount=100, selling_price=-1
            ),
            FormulaProductCost(
                owner_id=1, id="c1", product_id="splash", label="packaging", amount_per_piece=-0.5
            ),
            FormulaRow(
                owner_id=1,
                id="r_neg",
                formula_version_id="splash:v1",
                material_id="water",
                phase="Phase A",
                pct=-0.01,
            ),
            FormulaRow(
                owner_id=1,
                id="r_over",
                formula_version_id="splash:v1",
                material_id="water",
                phase="Phase A",
                pct=100.01,
            ),
        ]

        for bad in bad_cases:
            session.add(bad)
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()
            session.execute(text("PRAGMA foreign_keys = ON"))
    finally:
        session.close()
        engine.dispose()


def test_formula_rows_on_delete_restrict_blocks_deleting_in_use_material(tmp_path):
    engine, session = _make_sqlite_fk_session(tmp_path)
    try:
        mat_used = FormulaMaterial(owner_id=1, id="water", name="Water", unit="ml", density=1.0)
        mat_unused = FormulaMaterial(owner_id=1, id="unused", name="Unused", unit="g", density=1.0)
        session.add_all([
            mat_used,
            mat_unused,
            FormulaProduct(owner_id=1, id="splash", name="Splash", sell_unit="ml", fill_amount=200),
        ])
        session.flush()
        session.add_all([
            FormulaMaterialPrice(owner_id=1, id="unused:p1", material_id="unused", pack_qty=100, pack_price=50),
            FormulaVersion(owner_id=1, id="splash:v1", product_id="splash", version_no=1, status="draft"),
        ])
        session.flush()
        session.add(
            FormulaRow(
                owner_id=1,
                id="r1",
                formula_version_id="splash:v1",
                material_id="water",
                phase="Phase A",
                pct=100,
                sort_order=0,
            ),
        )
        session.commit()

        # Deleting a referenced material must raise IntegrityError (ON DELETE RESTRICT)
        session.delete(mat_used)
        with pytest.raises(IntegrityError):
            session.commit()
        session.rollback()
        session.execute(text("PRAGMA foreign_keys = ON"))

        # Deleting an unreferenced material succeeds and cascades to material_prices
        session.delete(mat_unused)
        session.commit()
        assert session.query(FormulaMaterialPrice).filter_by(owner_id=1, material_id="unused").count() == 0
    finally:
        session.close()
        engine.dispose()
