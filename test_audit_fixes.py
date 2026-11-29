"""
Regression tests for all Critical, High, Medium, and Low non-UI backend audit fixes.
"""
import base64
import io
import os
import zipfile
import pandas as pd
import pytest
from fastapi import APIRouter
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("ENV", "production")
os.environ.setdefault("TRUSTED_PROXY_COUNT", "1")

import crud
import database
import dependencies
import push_config
from database import Base, Note, ContentItem, Shipment
from main import app
from routers import formula_cogs as formula_cogs_router
from test_security_fixes import test_engine, TestSessionLocal


@pytest.fixture(autouse=True)
def setup_audit_db(monkeypatch):
    dependencies.limiter.reset()
    app.dependency_overrides.clear()
    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestSessionLocal)
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    db = TestSessionLocal()
    db.add_all([
        database.User(id=1, username="admin", password_hash="x", role="admin", is_admin=True),
        database.User(id=2, username="user", password_hash="x", role="user", is_admin=False),
        database.User(id=10, username="alice", password_hash="x", role="user", is_admin=False),
        database.User(id=20, username="bob", password_hash="x", role="user", is_admin=False),
    ])
    db.commit()
    db.close()
    yield
    dependencies.limiter.reset()
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=test_engine)


def _as_user(user_id=1, username="admin", is_admin=True):
    return {
        "id": user_id,
        "username": username,
        "role": "admin" if is_admin else "user",
        "is_admin": is_admin,
    }


def _sample_formula_payload():
    return {
        "expected_updated_at": None,
        "force": False,
        "materials": [
            {
                "id": "m" * 125,
                "name": "Shea Butter",
                "unit": "g",
                "density": 1.0,
                "supplier": "Supplier A",
                "is_active": True,
            }
        ],
        "material_prices": [
            {
                "id": None,
                "material_id": "m" * 125,
                "pack_qty": 1000,
                "pack_price": 450,
                "effective_from": "2026-11-20T12:00:00Z",
                "note": "initial",
            }
        ],
        "products": [
            {
                "id": "p" * 125,
                "name": "Body Butter",
                "sell_unit": "g",
                "fill_amount": 200,
                "measured_fill_g": None,
                "selling_price": 300,
            }
        ],
        "product_costs": [
            {
                "id": None,
                "product_id": "p" * 125,
                "label": "Packaging " + ("x" * 110),
                "amount_per_piece": 25,
            }
        ],
        "formula_versions": [
            {
                "id": "v1",
                "product_id": "p" * 125,
                "version_no": 1,
                "status": "draft",
            }
        ],
        "formula_rows": [
            {
                "id": "r1",
                "formula_version_id": "v1",
                "material_id": "m" * 125,
                "phase": "Active",
                "pct": 100,
                "is_trace": False,
                "note": None,
                "sort_order": 0,
            }
        ],
    }


def test_formula_cogs_reprepares_rls_session_after_commit(monkeypatch):
    """[C-1] PUT and POST /import must re-apply _prepare_db_session after commit before serializing."""
    events = []
    orig_prepare = formula_cogs_router._prepare_db_session
    orig_serialize = formula_cogs_router._serialize_snapshot

    def tracked_prepare(db, owner_id):
        events.append(("prepare", owner_id))
        return orig_prepare(db, owner_id)

    def tracked_serialize(db, owner_id):
        events.append(("serialize", owner_id))
        return orig_serialize(db, owner_id)

    monkeypatch.setattr(formula_cogs_router, "_prepare_db_session", tracked_prepare)
    monkeypatch.setattr(formula_cogs_router, "_serialize_snapshot", tracked_serialize)

    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)
    client = TestClient(app)

    res_import = client.post("/api/formula-cogs/import", json=_sample_formula_payload())
    assert res_import.status_code == 200, res_import.text
    assert events[-2:] == [("prepare", 1), ("serialize", 1)]

    events.clear()
    body = res_import.json()
    update_payload = _sample_formula_payload()
    update_payload["expected_updated_at"] = body["updated_at"]
    res_put = client.put("/api/formula-cogs", json=update_payload)
    assert res_put.status_code == 200, res_put.text
    assert events[-2:] == [("prepare", 1), ("serialize", 1)]


def test_formula_cogs_bounded_ids_version_cleanup_and_inf_rejection():
    """[H-9] Synthesized IDs stay <=128 chars, replaced versions are deleted, and inf/overflow returns 422."""
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)
    client = TestClient(app)

    res1 = client.put("/api/formula-cogs", json=_sample_formula_payload())
    assert res1.status_code == 200, res1.text
    snap1 = res1.json()
    assert all(len(p["id"]) <= 128 for p in snap1["material_prices"])
    assert all(len(c["id"]) <= 128 for c in snap1["product_costs"])

    # Replace version id v1 -> v2 with same version_no=1 (must delete orphaned v1)
    payload2 = _sample_formula_payload()
    payload2["expected_updated_at"] = snap1["updated_at"]
    payload2["formula_versions"][0]["id"] = "v2"
    payload2["formula_rows"][0]["formula_version_id"] = "v2"
    res2 = client.put("/api/formula-cogs", json=payload2)
    assert res2.status_code == 200, res2.text
    assert [v["id"] for v in res2.json()["formula_versions"]] == ["v2"]

    # Non-finite or out-of-range numeric values must return 422, not 500
    bad_payload = _sample_formula_payload()
    bad_payload["materials"][0]["density"] = 1e25
    res_bad = client.put("/api/formula-cogs", json=bad_payload)
    assert res_bad.status_code == 422


def test_notes_rejects_inf_audio_duration_and_defers_audio_and_scopes_owner():
    """[H-1, H-6, H-11, M-12] Reject inf audio_duration, defer list audio, enforce owner scoping, validate base64."""
    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(10, "alice", False)

    # 1. Non-finite float JSON overflow rejected cleanly (422)
    res_inf = client.post(
        "/api/notes",
        content=b'{"title":"Poison","audio_duration":1e309}',
        headers={"Content-Type": "application/json"},
    )
    assert res_inf.status_code == 422

    # 2. Invalid base64 / audio on text note rejected (400)
    res_bad_b64 = client.post(
        "/api/notes",
        json={"title": "Voice", "note_type": "voice", "audio_data": "!!!not-base64!!!"},
    )
    assert res_bad_b64.status_code == 400
    res_text_audio = client.post(
        "/api/notes",
        json={"title": "Text", "note_type": "text", "audio_data": base64.b64encode(b"abc").decode()},
    )
    assert res_text_audio.status_code == 400

    # 3. Valid voice note created by Alice -> list defers audio_data, detail returns it
    raw_audio = base64.b64encode(b"\x1a\x45\xdf\xa3test-webm-payload").decode()
    res_create = client.post(
        "/api/notes",
        json={"title": "Alice Voice", "note_type": "voice", "audio_data": raw_audio, "audio_duration": 3.5},
    )
    assert res_create.status_code == 200, res_create.text
    note_id = res_create.json()["id"]

    res_list = client.get("/api/notes")
    assert res_list.status_code == 200
    assert res_list.json()["total"] == 1
    list_item = res_list.json()["data"][0]
    assert list_item["has_audio"] is True
    assert "audio_data" not in list_item

    res_detail = client.get(f"/api/notes/{note_id}")
    assert res_detail.status_code == 200
    assert res_detail.json()["audio_data"] == raw_audio

    # 4. Bob (different non-admin user) cannot read, edit, or delete Alice's note
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(20, "bob", False)
    assert client.get("/api/notes").json()["total"] == 0
    assert client.get(f"/api/notes/{note_id}").status_code == 404
    assert client.delete(f"/api/notes/{note_id}").status_code == 404


def test_content_calendar_owner_scoping_and_real_date_validation():
    """[H-11, M-10, M-11] Reject impossible calendar dates and scope content items per owner."""
    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(10, "alice", False)

    assert client.post("/api/content", json={"date": "2026-02-30", "title": "Bad"}).status_code == 422
    assert client.post("/api/content", json={"date": "2026-99-99", "title": "Bad"}).status_code == 422
    assert client.get("/api/content?date_from=2026-2-1").status_code == 400

    res = client.post("/api/content", json={"date": "2026-03-15", "title": "Alice Reel", "visualIdea": "x" * 7000})
    assert res.status_code == 200
    item_id = res.json()["id"]

    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(20, "bob", False)
    assert client.get("/api/content").json()["total"] == 0
    assert client.delete(f"/api/content/{item_id}").status_code == 404


def test_shipment_restore_conflict_analytics_exclusions_and_rbac():
    """[H-10, H-11, M-6] Restore blocks duplicate active code (409), analytics excludes cancelled/returned, RBAC enforced."""
    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)

    excel_io = io.BytesIO()
    pd.DataFrame([
        {"الكود": "DUP1", "العميل": "ClientA", "الحالة": "جديد", "قيمة الطرد": 100},
        {"الكود": "CAN1", "العميل": "ClientA", "الحالة": "ملغى", "قيمة الطرد": 500},
        {"الكود": "RET1", "العميل": None, "الحالة": "تم الارجاع للراسل", "قيمة الطرد": 300},
    ]).to_excel(excel_io, index=False, engine="openpyxl")
    excel_io.seek(0)

    res_up = client.post(
        "/upload",
        files={"file": ("s.xlsx", excel_io, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert res_up.status_code == 200

    # Analytics total_value must exclude 'ملغى' and 'تم الارجاع للراسل' -> 100.0 only, top_client must be ClientA
    analytics = client.get("/api/analytics").json()
    assert analytics["summary"]["total_value"] == 100.0
    assert analytics["summary"]["top_client"] == "ClientA"

    # Soft-delete DUP1, re-upload DUP1, then restore old DUP1 -> must return 409 Conflict
    assert client.delete("/shipments/DUP1").status_code == 200
    re_io = io.BytesIO()
    pd.DataFrame([{"الكود": "DUP1", "العميل": "ClientA", "الحالة": "جديد", "قيمة الطرد": 120}]).to_excel(
        re_io, index=False, engine="openpyxl"
    )
    re_io.seek(0)
    assert client.post(
        "/upload",
        files={"file": ("s2.xlsx", re_io, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).status_code == 200
    assert client.post("/shipments/DUP1/restore").status_code == 409

    # Non-admin blocked from destructive/financial/upload routes
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(2, "user", False)
    assert client.delete("/shipments/DUP1").status_code == 403
    assert client.patch("/shipments/DUP1?amount=999").status_code == 403
    assert client.post("/shipments/DUP1/restore").status_code == 403


def test_zip_bomb_rejected_before_excel_parse():
    """[H-5] High-ratio ZIP decompression bomb is rejected with HTTP 400."""
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)
    client = TestClient(app)

    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"0" * (2 * 1024 * 1024))
    bomb.seek(0)

    res = client.post(
        "/upload",
        files={"file": ("bomb.xlsx", bomb, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert res.status_code == 400


def test_push_ssrf_blocked_and_unhandled_500_preserves_cors_and_security_headers():
    """[H-3, H-13] Private/HTTP push endpoints rejected (422) and 500 keeps CORS + security headers."""
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)
    client = TestClient(app, raise_server_exceptions=False)

    for bad_url in (
        "http://push.example.com/1",
        "https://127.0.0.1/hook",
        "https://169.254.169.254/latest/meta-data/",
        "https://localhost/internal",
    ):
        res = client.post(
            "/notifications/subscribe",
            json={"endpoint": bad_url, "keys": {"p256dh": "k", "auth": "a"}},
        )
        assert res.status_code == 422, bad_url

    # Unhandled 500 retains CORS and security headers
    crash_router = APIRouter()

    @crash_router.get("/api/test-audit-500")
    def boom():
        raise RuntimeError("boom")

    routes_before = list(app.routes)
    app.include_router(crash_router)
    try:
        res500 = client.get("/api/test-audit-500", headers={"Origin": "https://roadtoonemillion.me"})
        assert res500.status_code == 500
        assert res500.headers.get("access-control-allow-origin") == "https://roadtoonemillion.me"
        assert res500.headers.get("x-content-type-options") == "nosniff"
        assert res500.headers.get("cache-control") == "no-store"
    finally:
        app.routes[:] = routes_before


def test_dockerignore_exists_and_debug_env_removed():
    """[C-3, M-15] .dockerignore blocks secrets/VAPID/git/venv and debug_env.py is removed."""
    assert os.path.exists(".dockerignore")
    with open(".dockerignore", "r", encoding="utf-8") as f:
        content = f.read()
    for required in ("vapid_keys.json", ".env", ".git", ".venv"):
        assert required in content
    assert not os.path.exists("debug_env.py")


def test_crud_clean_int_and_parse_date_edge_cases():
    """[M-1] clean_int handles inf without OverflowError; parse_date handles bool, date, dayfirst."""
    import datetime as dt

    assert crud.clean_int("inf") == 0
    assert crud.clean_int(float("inf")) == 0
    assert crud.parse_date(True) is None
    assert crud.parse_date(False) is None
    assert crud.parse_date(dt.date(2026, 2, 4)) == dt.datetime(2026, 2, 4, 0, 0)
    assert crud.parse_date("04/02/2026 14:30") == dt.datetime(2026, 2, 4, 14, 30)


def test_analytics_date_range_and_gzip_compression():
    """Verify /api/analytics date_from/date_to filtering and GZip compression for large payloads."""
    app.dependency_overrides[dependencies.get_current_user] = lambda: _as_user(1, "admin", True)
    client = TestClient(app)

    excel_io = io.BytesIO()
    rows = [
        {"الكود": f"GZ{i:03d}", "التاريخ": "2026-02-01" if i < 15 else "2026-02-20", "العميل": "ClientX", "الحالة": "تم التسليم", "قيمة الطرد": 100}
        for i in range(30)
    ]
    pd.DataFrame(rows).to_excel(excel_io, index=False, engine="openpyxl")
    excel_io.seek(0)
    assert client.post(
        "/upload",
        files={"file": ("gz.xlsx", excel_io, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    ).status_code == 200

    # Date-filtered analytics
    res_range = client.get("/api/analytics?date_from=2026-02-01&date_to=2026-02-10")
    assert res_range.status_code == 200
    assert res_range.json()["summary"]["total_shipments"] == 15
    assert res_range.json()["summary"]["total_value"] == 1500.0
    assert client.get("/api/analytics?date_from=bad-date").status_code == 400

    # GZip compression on large JSON payload
    res_gz = client.get("/shipments?limit=100", headers={"Accept-Encoding": "gzip"})
    assert res_gz.status_code == 200
    assert res_gz.headers.get("content-encoding") == "gzip"
