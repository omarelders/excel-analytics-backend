"""Database schema, migration, constraint, and RLS tests for Formula COGS persistence."""
import importlib.util
import os
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

import database
import dependencies
from main import app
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


# ============================================================================
# Step 4A — API Integration Tests (/api/formula-cogs)
# ============================================================================


@pytest.fixture
def formula_api_client(monkeypatch):
    api_engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(api_engine, "connect")
    def _enable_fks(dbapi_conn, _connection_record):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    ApiSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=api_engine)
    monkeypatch.setattr(database, "engine", api_engine)
    monkeypatch.setattr(database, "SessionLocal", ApiSessionLocal)
    app.dependency_overrides.clear()
    Base.metadata.create_all(bind=api_engine)

    db = ApiSessionLocal()
    db.add_all([
        User(id=1, username="omar", password_hash="x", role="admin", is_admin=True),
        User(id=2, username="mariam", password_hash="x", role="user", is_admin=False),
    ])
    db.commit()
    db.close()

    client = TestClient(app)

    def as_user(user_id: int, username: str = "omar"):
        app.dependency_overrides[dependencies.get_current_user] = lambda: {
            "id": user_id,
            "username": username,
            "role": "user",
            "is_admin": False,
        }

    try:
        yield client, as_user, ApiSessionLocal
    finally:
        app.dependency_overrides.clear()
        Base.metadata.drop_all(bind=api_engine)
        api_engine.dispose()


def _sample_payload(water_price: float = 65.0, measured_fill_g: float | None = 183.0):
    return {
        "materials": [
            {
                "id": "water",
                "name": "Distilled Water",
                "unit": "ml",
                "density": 1.0,
                "supplier": None,
                "is_active": True,
            },
            {
                "id": "frag",
                "name": "Vanilla 28",
                "unit": "g",
                "density": 0.98,
                "supplier": "Supplier A",
                "is_active": True,
            },
            {
                "id": "unused_mat",
                "name": "Unused Mat",
                "unit": "g",
                "density": 1.1,
                "supplier": None,
                "is_active": True,
            },
        ],
        "material_prices": [
            {"id": "water:p1", "material_id": "water", "pack_qty": 5000, "pack_price": water_price},
            {"id": "frag:p1", "material_id": "frag", "pack_qty": 100, "pack_price": 445},
            {"id": "unused_mat:p1", "material_id": "unused_mat", "pack_qty": 100, "pack_price": 50},
        ],
        "products": [
            {
                "id": "body_butter",
                "name": "Body Butter",
                "sell_unit": "g",
                "fill_amount": 250,
                "measured_fill_g": None,
                "selling_price": 320,
            },
            {
                "id": "body_splash",
                "name": "Body Splash",
                "sell_unit": "ml",
                "fill_amount": 200,
                "measured_fill_g": measured_fill_g,
                "selling_price": 240,
            },
        ],
        "product_costs": [
            {"id": "body_butter:packaging", "product_id": "body_butter", "label": "packaging", "amount_per_piece": 15},
            {"id": "body_butter:stickers", "product_id": "body_butter", "label": "stickers", "amount_per_piece": 4},
            {"id": "body_splash:packaging", "product_id": "body_splash", "label": "packaging", "amount_per_piece": 12},
            {"id": "body_splash:stickers", "product_id": "body_splash", "label": "stickers", "amount_per_piece": 3},
        ],
        "formula_versions": [
            {"id": "body_butter:v1", "product_id": "body_butter", "version_no": 1, "status": "draft"},
            {"id": "body_splash:v1", "product_id": "body_splash", "version_no": 1, "status": "draft"},
        ],
        "formula_rows": [
            {
                "id": "bb-1",
                "formula_version_id": "body_butter:v1",
                "material_id": "water",
                "phase": "Water Phase",
                "pct": 90.0,
                "is_trace": False,
                "note": None,
                "sort_order": 0,
            },
            {
                "id": "bb-2",
                "formula_version_id": "body_butter:v1",
                "material_id": "frag",
                "phase": "Cool Down",
                "pct": 1.0,
                "is_trace": True,
                "note": "top note",
                "sort_order": 1,
            },
            {
                "id": "bs-1",
                "formula_version_id": "body_splash:v1",
                "material_id": "water",
                "phase": "Phase B",
                "pct": 100.0,
                "is_trace": False,
                "note": None,
                "sort_order": 0,
            },
        ],
    }


def test_formula_cogs_requires_authentication(formula_api_client):
    client, _as_user, _Session = formula_api_client
    assert client.get("/api/formula-cogs").status_code == 401
    assert client.put("/api/formula-cogs", json=_sample_payload()).status_code == 401
    assert client.post("/api/formula-cogs/import", json=_sample_payload()).status_code == 401


def test_formula_cogs_put_get_roundtrip_and_append_only_prices(formula_api_client):
    client, as_user, _Session = formula_api_client
    as_user(1, "omar")

    empty = client.get("/api/formula-cogs")
    assert empty.status_code == 200
    assert empty.json()["has_data"] is False
    assert empty.json()["updated_at"] is None
    assert empty.json()["materials"] == []

    # Initial save
    res1 = client.put("/api/formula-cogs", json={"expected_updated_at": None, **_sample_payload(water_price=65.0)})
    assert res1.status_code == 200
    data1 = res1.json()
    assert data1["has_data"] is True
    assert data1["updated_at"] is not None
    assert [m["id"] for m in data1["materials"]] == ["water", "frag", "unused_mat"]
    assert data1["products"][1]["measured_fill_g"] == 183.0
    assert [r["id"] for r in data1["formula_rows"]] == ["bb-1", "bb-2", "bs-1"]
    assert data1["formula_rows"][1]["is_trace"] is True

    # Re-saving unchanged prices does NOT append duplicate material_prices rows
    res_same = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": data1["updated_at"], **_sample_payload(water_price=65.0)},
    )
    assert res_same.status_code == 200
    data_same = res_same.json()
    assert len(data_same["material_prices"]) == 3

    # Updating water price appends a new row while preserving history
    res2 = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": data_same["updated_at"], **_sample_payload(water_price=82.5)},
    )
    assert res2.status_code == 200
    data2 = res2.json()
    water_prices = [p for p in data2["material_prices"] if p["material_id"] == "water"]
    assert len(water_prices) == 2
    assert water_prices[0]["pack_price"] == 65.0
    assert water_prices[1]["pack_price"] == 82.5
    assert water_prices[1]["effective_from"] > water_prices[0]["effective_from"]

    # GET matches PUT response
    fetched = client.get("/api/formula-cogs")
    assert fetched.status_code == 200
    assert fetched.json() == data2


def test_formula_cogs_optimistic_concurrency_and_force_overwrite(formula_api_client):
    client, as_user, _Session = formula_api_client
    as_user(1, "omar")

    res1 = client.put("/api/formula-cogs", json={"expected_updated_at": None, **_sample_payload(water_price=65.0)})
    assert res1.status_code == 200
    ts1 = res1.json()["updated_at"]

    res2 = client.put("/api/formula-cogs", json={"expected_updated_at": ts1, **_sample_payload(water_price=75.0)})
    assert res2.status_code == 200
    ts2 = res2.json()["updated_at"]
    assert ts2 != ts1

    # Stale expected_updated_at (ts1 or None) must return 409 CONFLICT without overwriting
    conflict_stale = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": ts1, **_sample_payload(water_price=999.0)},
    )
    assert conflict_stale.status_code == 409
    assert conflict_stale.json()["detail"]["code"] == "CONFLICT"
    assert conflict_stale.json()["detail"]["server_updated_at"] == ts2

    conflict_none = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": None, **_sample_payload(water_price=999.0)},
    )
    assert conflict_none.status_code == 409

    # Server still holds 75.0
    latest_water = [
        p for p in client.get("/api/formula-cogs").json()["material_prices"] if p["material_id"] == "water"
    ][-1]
    assert latest_water["pack_price"] == 75.0

    # force=True (explicit reset) overwrites cleanly
    forced = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": ts1, "force": True, **_sample_payload(water_price=60.0)},
    )
    assert forced.status_code == 200
    latest_after_force = [
        p for p in forced.json()["material_prices"] if p["material_id"] == "water"
    ][-1]
    assert latest_after_force["pack_price"] == 60.0


def test_formula_cogs_owner_isolation_across_users(formula_api_client):
    client, as_user, _Session = formula_api_client

    as_user(1, "omar")
    r1 = client.put("/api/formula-cogs", json={"expected_updated_at": None, **_sample_payload(water_price=65.0)})
    assert r1.status_code == 200

    # User 2 starts empty and saves their own water & body_butter with different price
    as_user(2, "mariam")
    assert client.get("/api/formula-cogs").json()["has_data"] is False
    r2 = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": None, **_sample_payload(water_price=120.0, measured_fill_g=190.0)},
    )
    assert r2.status_code == 200
    water_u2 = [p for p in r2.json()["material_prices"] if p["material_id"] == "water"][-1]
    assert water_u2["pack_price"] == 120.0

    # User 1's data is untouched
    as_user(1, "omar")
    user1_data = client.get("/api/formula-cogs").json()
    water_u1 = [p for p in user1_data["material_prices"] if p["material_id"] == "water"][-1]
    assert water_u1["pack_price"] == 65.0
    assert user1_data["products"][1]["measured_fill_g"] == 183.0


def test_formula_cogs_on_delete_restrict_and_transaction_rollback(formula_api_client):
    client, as_user, _Session = formula_api_client
    as_user(1, "omar")

    res1 = client.put("/api/formula-cogs", json={"expected_updated_at": None, **_sample_payload(water_price=65.0)})
    ts1 = res1.json()["updated_at"]

    # Attempt to delete 'water' while formula_rows still references 'water' -> 409 MATERIAL_IN_USE
    in_use_delete_payload = _sample_payload(water_price=99.0)
    in_use_delete_payload["materials"] = [m for m in in_use_delete_payload["materials"] if m["id"] != "water"]
    in_use_delete_payload["material_prices"] = [
        p for p in in_use_delete_payload["material_prices"] if p["material_id"] != "water"
    ]
    in_use_delete_payload["products"][0]["selling_price"] = 999  # must roll back atomically too

    res_restrict = client.put(
        "/api/formula-cogs",
        json={"expected_updated_at": ts1, **in_use_delete_payload},
    )
    assert res_restrict.status_code == 409
    assert res_restrict.json()["detail"]["code"] == "MATERIAL_IN_USE"

    # Transaction rolled back: selling_price is still 320 and water still present
    snapshot_after = client.get("/api/formula-cogs").json()
    assert snapshot_after["products"][0]["selling_price"] == 320.0
    assert any(m["id"] == "water" for m in snapshot_after["materials"])

    # Invalid pct > 100 -> 422 and DB untouched
    bad_pct_payload = _sample_payload(water_price=65.0)
    bad_pct_payload["products"][0]["selling_price"] = 777
    bad_pct_payload["formula_rows"][0]["pct"] = 105.0
    res_bad = client.put("/api/formula-cogs", json={"expected_updated_at": ts1, **bad_pct_payload})
    assert res_bad.status_code == 422
    assert client.get("/api/formula-cogs").json()["products"][0]["selling_price"] == 320.0

    # Deleting an unreferenced material succeeds cleanly
    ok_delete_payload = _sample_payload(water_price=65.0)
    ok_delete_payload["materials"] = [m for m in ok_delete_payload["materials"] if m["id"] != "unused_mat"]
    ok_delete_payload["material_prices"] = [
        p for p in ok_delete_payload["material_prices"] if p["material_id"] != "unused_mat"
    ]
    res_ok = client.put("/api/formula-cogs", json={"expected_updated_at": ts1, **ok_delete_payload})
    assert res_ok.status_code == 200
    assert [m["id"] for m in res_ok.json()["materials"]] == ["water", "frag"]


def test_formula_cogs_import_is_one_time_and_idempotent(formula_api_client):
    client, as_user, _Session = formula_api_client
    as_user(1, "omar")

    first = client.post("/api/formula-cogs/import", json=_sample_payload(water_price=88.0))
    assert first.status_code == 200
    first_json = first.json()
    assert first_json["imported"] is True
    assert first_json["already_populated"] is False
    water_first = [p for p in first_json["material_prices"] if p["material_id"] == "water"][-1]
    assert water_first["pack_price"] == 88.0

    # Second import call does NOT overwrite existing server data
    second = client.post("/api/formula-cogs/import", json=_sample_payload(water_price=500.0))
    assert second.status_code == 200
    second_json = second.json()
    assert second_json["imported"] is False
    assert second_json["already_populated"] is True
    water_second = [p for p in second_json["material_prices"] if p["material_id"] == "water"][-1]
    assert water_second["pack_price"] == 88.0

