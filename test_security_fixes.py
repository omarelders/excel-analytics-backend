"""
Comprehensive verification test suite for Priority 0 and Priority 1 backend security fixes.
"""
import io
import os
import re
import asyncio
import hashlib
import logging
import subprocess
import sys
import importlib.util
from urllib.parse import urlsplit
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text, event, inspect
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
import bcrypt
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext

# Setup test environment
os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["ENV"] = "production"

# Bind in-memory SQLite database with StaticPool so all connections share the same memory DB
test_engine = create_engine(
    "sqlite:///:memory:",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool
)
TestSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

import database
database.engine = test_engine
database.SessionLocal = TestSessionLocal

from database import Base, User, UserSession
import dependencies
import main
from main import app
import seed_users
from routers import auth as auth_router
from fastapi.middleware.cors import CORSMiddleware


@pytest.fixture(autouse=True)
def setup_db(monkeypatch):
    dependencies.limiter.reset()
    app.dependency_overrides.clear()
    monkeypatch.setattr(database, "engine", test_engine)
    monkeypatch.setattr(database, "SessionLocal", TestSessionLocal)
    Base.metadata.drop_all(bind=test_engine)
    Base.metadata.create_all(bind=test_engine)
    yield
    dependencies.limiter.reset()
    Base.metadata.drop_all(bind=test_engine)
    app.dependency_overrides.clear()
    if os.path.exists("uploads"):
        for f in os.listdir("uploads"):
            if f.endswith(".xlsx"):
                try:
                    os.remove(os.path.join("uploads", f))
                except OSError:
                    pass


def test_dead_files_deleted():
    """Verify dead/insecure code files are completely removed from repo root"""
    assert not os.path.exists("main_backup.py"), "main_backup.py must be deleted"
    assert not os.path.exists("fix_shipments.py"), "fix_shipments.py must be deleted"
    assert not os.path.exists("force_create_content_table.py"), "force_create_content_table.py must be deleted"


def test_procfile_and_dockerfile():
    """Verify Procfile and Dockerfile no longer call seed_users.py on deployment"""
    with open("Procfile", "r", encoding="utf-8") as f:
        procfile_content = f.read()
    assert "seed_users.py" not in procfile_content, "Procfile must not execute seed_users.py"

    with open("Dockerfile", "r", encoding="utf-8") as f:
        dockerfile_content = f.read()
    assert "python seed_users.py" not in dockerfile_content, "Dockerfile must not execute seed_users.py"


def test_seed_users_no_hardcoded_passwords_and_skip_overwrite(monkeypatch):
    """Verify seed_users requires env vars, never overwrites existing users, and has no hardcoded passwords"""
    # 1. Inspect file source to ensure passwords stripped
    with open("seed_users.py", "r", encoding="utf-8") as f:
        seed_code = f.read()
    assert "omarelders1968$$" not in seed_code
    assert "mariamelders1968$$" not in seed_code

    # 2. Test seeding without env vars -> does not insert anything
    monkeypatch.delenv("SEED_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("SEED_OMAR_PASSWORD", raising=False)
    monkeypatch.delenv("SEED_MARIAM_PASSWORD", raising=False)
    seed_users.seed()

    db = TestSessionLocal()
    assert db.query(User).count() == 0
    db.close()

    # 3. Test seeding with env vars
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "SuperSecurePassword123!")
    seed_users.seed()

    db = TestSessionLocal()
    users = db.query(User).all()
    assert len(users) == 2
    omar = db.query(User).filter(User.username == "omar").first()
    assert omar is not None
    assert omar.role == "admin"
    assert omar.is_admin is True
    original_hash = omar.password_hash
    db.close()

    # 4. Test re-seed with a DIFFERENT password -> MUST NOT OVERWRITE
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "NewAttemptedPassword999!")
    seed_users.seed()

    db = TestSessionLocal()
    omar_after = db.query(User).filter(User.username == "omar").first()
    assert omar_after.password_hash == original_hash, "Seeding must not overwrite existing user password"
    db.close()


def test_security_headers_and_cors(monkeypatch):
    """Verify security headers are attached to responses and CORS restricts non-production domains"""
    client = TestClient(app)

    response = client.get("/health")
    assert response.status_code == 200
    headers = response.headers
    assert headers.get("X-Content-Type-Options") == "nosniff"
    assert headers.get("X-Frame-Options") == "DENY"
    assert "Strict-Transport-Security" in headers
    assert headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert headers.get("Permissions-Policy") == "geolocation=(), microphone=(), camera=()"
    assert "Content-Security-Policy" in headers
    assert "default-src 'self'" in headers.get("Content-Security-Policy")

    # Allowed production origin gets Access-Control-Allow-Origin
    res_allowed = client.get("/health", headers={"Origin": "https://roadtoonemillion.me"})
    assert res_allowed.headers.get("access-control-allow-origin") == "https://roadtoonemillion.me"

    # Disallowed origin does NOT receive Access-Control-Allow-Origin
    res_blocked = client.get("/health", headers={"Origin": "http://malicious-site.example.com"})
    assert "access-control-allow-origin" not in res_blocked.headers

    # When in production, localhost origin is rejected
    monkeypatch.setenv("ENV", "production")
    res_local_blocked = client.get("/health", headers={"Origin": "http://localhost:5173"})
    assert "access-control-allow-origin" not in res_local_blocked.headers


PRODUCTION_ORIGINS = [
    "https://roadtoonemillion.me",
    "https://www.roadtoonemillion.me",
]


def _installed_cors_allow_origins() -> list:
    """The allow-list the running app was actually built with.

    Read off the middleware the app installed at import time, so a wiring test
    compares what the app does rather than what a helper says it should do.
    """
    for middleware in app.user_middleware:
        if middleware.cls is CORSMiddleware:
            return list(middleware.kwargs["allow_origins"])
    raise AssertionError("CORSMiddleware is not installed on the app")


def test_cors_origins_refuses_localhost_in_production(caplog):
    """A localhost CORS_ORIGINS entry cannot re-enter the production allow-list.

    The allow-list is frozen when main is imported, so what is tested here is
    build_cors_origins() itself - the one place the decision is now made - and
    test_main_passes_cors_origins_through_the_validating_builder proves the app
    actually uses it. monkeypatch.setenv would prove nothing against frozen
    module state.
    """
    with caplog.at_level("WARNING", logger="main"):
        origins = main.build_cors_origins(True, "http://localhost:5173,http://127.0.0.1:5173")

    assert origins == PRODUCTION_ORIGINS, (
        "a localhost/loopback entry must be refused in production, not appended"
    )
    assert "http://localhost:5173" not in origins
    assert "http://127.0.0.1:5173" not in origins
    # The refusal must not be silent: the operator has to be able to see which
    # stale entry was dropped.
    warning = "\n".join(record.getMessage() for record in caplog.records)
    assert "http://localhost:5173" in warning
    assert "http://127.0.0.1:5173" in warning


def test_cors_origins_refuses_every_loopback_spelling_in_production(caplog):
    """Any spelling of "this machine" is refused, including outside 127.0.0.1."""
    loopback = [
        "http://localhost:5173",
        "http://LOCALHOST:5173",
        "http://localhost",
        "http://app.localhost:5173",  # RFC 6761: every .localhost name is loopback
        "http://a.b.localhost:5173",
        "http://127.0.0.1:5173",
        "http://127.0.0.1:3000",
        "http://127.55.55.55:8080",  # 127.0.0.0/8 is all loopback
        "http://0177.0.0.1",  # octal for 127.0.0.1
        "http://0x7f.0.0.1",  # hexadecimal for the same address
        "http://127.000.000.001",  # zero-padded decimal
        "http://127.1",  # short form for 127.0.0.1
        "http://2130706433",  # the same address as one integer
        "http://[::1]:5173",
        "http://[::ffff:127.0.0.1]:5173",  # IPv4-mapped IPv6 loopback
        "http://0.0.0.0:5173",
        # The trailing dot is the DNS root label and names the same host without
        # it, and neither ipaddress nor inet_aton accepts it - so an unstripped
        # "127.1." parses as neither an IP nor a name.
        "http://localhost.:5173",
        "http://127.0.0.1.:5173",
        "http://127.1.",
        "http://0.0.0.0.",
        "http://app.localhost.",
    ]
    with caplog.at_level("WARNING", logger="main"):
        origins = main.build_cors_origins(True, ",".join(loopback))

    assert origins == PRODUCTION_ORIGINS, loopback

    # A non-loopback entry is still accepted in production, so the guard blocks
    # loopback specifically rather than the whole variable.
    with caplog.at_level("WARNING", logger="main"):
        mixed = main.build_cors_origins(
            True, "http://localhost:5173, https://extra.example.com"
        )
    assert mixed == PRODUCTION_ORIGINS + ["https://extra.example.com"]

    # Substring matching would be a false positive here: these hosts are not
    # this machine even though they contain "localhost". The trailing dot is the
    # root label and does not change who they belong to either.
    with caplog.at_level("WARNING", logger="main"):
        decoys = main.build_cors_origins(
            True,
            "https://notlocalhost.example.com,http://localhost.evil.com,"
            "http://roadtoonemillion.me.",
        )
    assert decoys == PRODUCTION_ORIGINS + [
        "https://notlocalhost.example.com",
        "http://localhost.evil.com",
        "http://roadtoonemillion.me.",
    ]

    # Garbage that cannot be a browser Origin at all is refused rather than
    # appended, so a typo cannot quietly widen the allow-list.
    with caplog.at_level("WARNING", logger="main"):
        junk = main.build_cors_origins(True, "localhost:5173,example.com")
    assert junk == PRODUCTION_ORIGINS


def test_cors_origins_treats_the_dns_root_dot_as_the_same_host():
    """A trailing dot names the same host without it, in both directions.

    The dot is the DNS root label, so "127.1." is 127.0.0.1 and "localhost." is
    localhost - and "roadtoonemillion.me." is still somebody else's server.
    Either parser in _is_loopback_ip rejects a trailing dot, so the host has to
    be normalised before it is interpreted, or the dot becomes a way to spell a
    loopback host that is not recognised as one.

    Asserted through the predicate as well as through build_cors_origins, so the
    refusal and the "do not over-block" side fail separately.
    """
    loopback = [
        "http://localhost.:5173",
        "http://127.0.0.1.:5173",
        "http://127.1.",
        "http://0.0.0.0.",
        "http://app.localhost.",
    ]
    for origin in loopback:
        assert main._is_local_origin(origin), origin

    origins = main.build_cors_origins(True, ",".join(loopback))
    assert origins == PRODUCTION_ORIGINS, origins

    # Stripping the root label must not turn another domain into this machine.
    accepted = [
        "https://notlocalhost.example.com",
        "http://roadtoonemillion.me.",
        "http://localhost.evil.com.",
    ]
    for origin in accepted:
        assert not main._is_local_origin(origin), origin
    assert main.build_cors_origins(True, ",".join(accepted)) == PRODUCTION_ORIGINS + accepted


def test_cors_origins_accepts_localhost_in_development(caplog):
    """Development keeps the localhost origins, built-in and from the env."""
    with caplog.at_level("WARNING", logger="main"):
        origins = main.build_cors_origins(False, "http://localhost:5173")

    assert "http://localhost:5173" in origins
    assert "http://127.0.0.1:5173" in origins
    assert not [record for record in caplog.records if record.levelno >= logging.WARNING], (
        "nothing is refused in development"
    )


def test_main_passes_cors_origins_through_the_validating_builder():
    """main.py builds its allow-list with the validating function, and nothing else.

    The bug was that CORS_ORIGINS was appended *after* the production
    restriction, so what has to hold is not "the list looks right today" but
    "the list can only be produced by the function that refuses loopback". This
    asserts the wiring on the app that is actually running plus the source of
    main.py, because reading app state after monkeypatch.setenv would pass
    vacuously: the allow-list is frozen at import time.
    test_cors_origins_env_override_cannot_reintroduce_localhost_in_production is
    the behavioral half - it boots the app with the variable set.
    """
    with open("main.py", "r", encoding="utf-8") as f:
        source = f.read()

    assert "cors_origins = build_cors_origins(" in source, (
        "main.py must build its allow-list through build_cors_origins"
    )
    assert not re.search(r"cors_origins\s*(\.extend\(|\+=)", source), (
        "extending the allow-list outside build_cors_origins bypasses the "
        "production loopback check"
    )
    env_reads = re.findall(
        r"os\.(?:environ\.get|getenv)\(\s*['\"]CORS_ORIGINS['\"]", source
    )
    assert len(env_reads) == 1, (
        "CORS_ORIGINS must be read exactly once, by the call that validates it"
    )

    # The app installed exactly what the validating builder produces for the
    # environment it was imported under.
    expected = main.build_cors_origins(
        main.is_production, os.environ.get("CORS_ORIGINS", "")
    )
    assert _installed_cors_allow_origins() == expected
    assert main.is_production is True, "the suite runs under ENV=production"
    assert all(
        not main._is_local_origin(origin)
        for origin in _installed_cors_allow_origins()
    ), "the installed production allow-list must contain no loopback origin"


# Booted in a fresh interpreter on purpose: main.py reads CORS_ORIGINS at import
# time, so an in-process monkeypatch.setenv can only ever move module state that
# has already been frozen. Print, do not raise, so the parent asserts on what
# the real CORSMiddleware answered.
_CORS_PROBE = """
from fastapi.testclient import TestClient
import main

client = TestClient(main.app)
print("ALLOWLIST " + ",".join(main.cors_origins))
for origin in ("http://localhost:5173", "https://extra.example.com"):
    response = client.get("/health", headers={"Origin": origin})
    print("ACAO " + origin + " -> " + (response.headers.get("access-control-allow-origin") or "<none>"))
"""


def test_cors_origins_env_override_cannot_reintroduce_localhost_in_production(tmp_path):
    """A booted production app refuses a localhost CORS_ORIGINS entry end to end.

    Running the app in a subprocess with the variable set is what makes this
    behavioral rather than textual: the old bug - the env override appended
    after the production restriction - is invisible in-process, where the
    allow-list was already frozen without the variable, and visible here,
    where the boot reads it.
    """
    db_url = f"sqlite:///{(tmp_path / 'cors.sqlite3').as_posix()}"
    env = dict(
        os.environ,
        ENV="production",
        DATABASE_URL=db_url,
        TRUSTED_PROXY_COUNT="1",
        CORS_ORIGINS="http://localhost:5173,https://extra.example.com",
    )

    result = subprocess.run(
        [sys.executable, "-c", _CORS_PROBE],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)

    assert "ACAO http://localhost:5173 -> <none>" in result.stdout, (
        "a localhost entry refused at the allow-list must not be echoed by the "
        "middleware either",
        result.stdout,
        result.stderr,
    )
    assert "ACAO https://extra.example.com -> https://extra.example.com" in result.stdout, (
        "a non-loopback entry is still a legitimate production origin",
        result.stdout,
        result.stderr,
    )
    assert "Refusing CORS_ORIGINS entry 'http://localhost:5173'" in (
        result.stdout + result.stderr
    ), "the refusal must name the entry it dropped"


def test_global_exception_handler():
    """Verify unhandled exceptions return HTTP 500 with generic detail and no stack trace"""
    from fastapi import APIRouter
    test_router = APIRouter()

    @test_router.get("/api/test-crash")
    def crash_endpoint():
        raise RuntimeError("SecretDatabaseInternalConnectionError at 192.168.1.1:5432")

    routes_before = list(app.routes)
    app.include_router(test_router)
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get("/api/test-crash")
    assert response.status_code == 500
    data = response.json()
    assert data == {"detail": "Internal server error"}
    try:
        response = client.get("/api/test-crash")
        assert response.status_code == 500
        data = response.json()
        assert data == {"detail": "Internal server error"}
        assert "SecretDatabaseInternalConnectionError" not in str(data)
    finally:
        app.routes[:] = routes_before


def test_auth_session_hashing_and_cookie_security(monkeypatch):
    """Verify session tokens are hashed in DB, cookies are secure, and get_current_user works with hash"""
    monkeypatch.setenv("ENV", "production")
    client = TestClient(app)

    # 1. Create a user
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"mysecretpassword", salt).decode("utf-8")
    db = TestSessionLocal()
    test_user = User(username="testuser", password_hash=pw_hash)
    db.add(test_user)
    db.commit()
    db.close()

    # 2. Login
    login_res = client.post("/api/auth/login", data={"username": "testuser", "password": "mysecretpassword"})
    assert login_res.status_code == 200
    
    # Check cookie
    assert "session_token" in login_res.cookies
    raw_cookie_token = login_res.cookies["session_token"]
    assert len(raw_cookie_token) > 0

    # Verify cookie flags from Set-Cookie header
    set_cookie_header = login_res.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie_header
    assert "samesite=strict" in set_cookie_header
    assert "secure" in set_cookie_header

    # Verify raw token is NOT in database; only SHA-256 hash is in database
    expected_hash = hashlib.sha256(raw_cookie_token.encode("utf-8")).hexdigest()
    db = TestSessionLocal()
    session_row = db.query(UserSession).first()
    assert session_row is not None
    assert session_row.token == expected_hash, "Database must store SHA-256 hash of token, not raw token"
    assert session_row.token != raw_cookie_token
    db.close()

    # 3. Call protected endpoint /api/auth/me
    me_res = client.get("/api/auth/me", cookies={"session_token": raw_cookie_token})
    assert me_res.status_code == 200
    assert me_res.json()["username"] == "testuser"

    # 4. Calling with an invalid or expired cookie fails
    bad_res = client.get("/api/auth/me", cookies={"session_token": "invalid_fake_token"})
    assert bad_res.status_code == 401

    # 5. Logout
    logout_res = client.post("/api/auth/logout", cookies={"session_token": raw_cookie_token})
    assert logout_res.status_code == 200
    
    # Session row must be deleted from DB
    db = TestSessionLocal()
    assert db.query(UserSession).count() == 0
    db.close()


def test_upload_magic_bytes_and_chunked_validation():
    """Verify file uploads check ZIP magic bytes (50 4B 03 04) and reject invalid/fake Excel files"""
    # 1. Setup authenticated user
    client = TestClient(app)
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"validpass123", salt).decode("utf-8")
    db = TestSessionLocal()
    test_user = User(username="uploader_user", password_hash=pw_hash, role="admin", is_admin=True)
    db.add(test_user)
    db.commit()
    db.close()

    login_res = client.post("/api/auth/login", data={"username": "uploader_user", "password": "validpass123"})
    assert login_res.status_code == 200
    auth_cookies = {"session_token": login_res.cookies["session_token"]}

    # 2. Invalid signature (e.g. text file pretending to be .xlsx)
    fake_xlsx_content = b"This is not a real zip or xlsx file"
    fake_file = io.BytesIO(fake_xlsx_content)
    res = client.post(
        "/upload",
        files={"file": ("fake.xlsx", fake_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    assert res.status_code == 400
    assert "Invalid Excel file format" in res.json()["detail"] or "signature" in res.json()["detail"]

    # 3. Payment upload with invalid signature
    fake_payment_file = io.BytesIO(b"Fake content with xlsx extension")
    res_pay = client.post(
        "/payments/upload",
        files={"file": ("fake_payment.xlsx", fake_payment_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    assert res_pay.status_code == 400
    assert "Invalid Excel file format" in res_pay.json()["detail"]

    # 4. Valid zip magic bytes (50 4B 03 04)
    import pandas as pd
    excel_io = io.BytesIO()
    df = pd.DataFrame([{"الكود": "C01", "العميل": "Client1", "الحالة": "جديد", "قيمة الطرد": 50, "الرسوم": 5}])
    df.to_excel(excel_io, index=False)
    excel_bytes = excel_io.getvalue()
    assert excel_bytes.startswith(b"\x50\x4b\x03\x04")

    excel_io.seek(0)
    res_valid = client.post(
        "/upload",
        files={"file": ("valid.xlsx", excel_io, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    assert res_valid.status_code == 200
    assert res_valid.json()["status"] == "success"


def test_upload_size_limit_and_empty_file():
    """Verify upload size guard rejects oversized files (> 10MB) and empty files without leaking files on disk"""
    client = TestClient(app)
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"securepass99", salt).decode("utf-8")
    db = TestSessionLocal()
    test_user = User(username="size_user", password_hash=pw_hash, role="admin", is_admin=True)
    db.add(test_user)
    db.commit()
    db.close()

    login_res = client.post("/api/auth/login", data={"username": "size_user", "password": "securepass99"})
    auth_cookies = {"session_token": login_res.cookies["session_token"]}

    # 1. Test empty file (0 bytes)
    empty_file = io.BytesIO(b"")
    res_empty = client.post(
        "/upload",
        files={"file": ("empty.xlsx", empty_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    assert res_empty.status_code == 400

    # 2. Test oversized file (> 10MB) with valid magic header
    # 11 MB file starting with ZIP header
    oversized_data = b"\x50\x4b\x03\x04" + b"\x00" * (11 * 1024 * 1024)
    oversized_file = io.BytesIO(oversized_data)
    
    files_before = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    res_oversized = client.post(
        "/upload",
        files={"file": ("oversized.xlsx", oversized_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    assert res_oversized.status_code == 400
    assert "File too large" in res_oversized.json()["detail"]

    # Verify no leaked residual file left in uploads folder
    files_after = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    assert files_after == files_before, "Oversized upload must clean up and not leave leaked file on disk"


def test_login_exception_hiding(monkeypatch):
    """Verify internal database exceptions during login do not leak raw exception messages"""
    client = TestClient(app, raise_server_exceptions=False)
    
    # Force SessionLocal to throw unexpected error
    def faulty_session():
        raise RuntimeError("FATAL_INTERNAL_DB_CRASH_SECRET_CONNECTION_STRING")

    monkeypatch.setattr(database, "SessionLocal", faulty_session)
    
    res = client.post("/api/auth/login", data={"username": "any", "password": "any"})
    assert res.status_code == 500
    assert res.json() == {"detail": "Login failed"}
    assert "FATAL_INTERNAL_DB_CRASH_SECRET_CONNECTION_STRING" not in res.text


def test_corrupt_zip_upload_cleanup():
    """Verify corrupt zip starting with magic bytes 50 4B 03 04 is rejected without leaking file on disk"""
    client = TestClient(app)
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"securepass99", salt).decode("utf-8")
    db = TestSessionLocal()
    test_user = User(username="corrupt_tester", password_hash=pw_hash, role="admin", is_admin=True)
    db.add(test_user)
    db.commit()
    db.close()

    login_res = client.post("/api/auth/login", data={"username": "corrupt_tester", "password": "securepass99"})
    auth_cookies = {"session_token": login_res.cookies["session_token"]}

    # Valid ZIP header followed by invalid/corrupted records
    corrupt_zip = b"\x50\x4b\x03\x04\x00\x00\x00\x00corrupt_payload_data_not_valid_openxml"
    corrupt_file = io.BytesIO(corrupt_zip)

    files_before = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    res = client.post(
        "/upload",
        files={"file": ("corrupt.xlsx", corrupt_file, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    # Endpoints report error and must NOT leave the corrupted file on disk
    files_after = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    assert files_after == files_before, f"Corrupted file must be cleaned up from disk, leaked: {files_after - files_before}"

    # Also test payments upload endpoint with corrupt zip
    corrupt_payment = io.BytesIO(corrupt_zip)
    res_pay = client.post(
        "/payments/upload",
        files={"file": ("corrupt_payment.xlsx", corrupt_payment, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        cookies=auth_cookies
    )
    files_after_pay = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    assert files_after_pay == files_before, f"Corrupted payment file must be cleaned up from disk, leaked: {files_after_pay - files_before}"


def test_seed_users_no_unicode_crash(monkeypatch):
    """Verify seed_users.seed() prints safely without UnicodeEncodeError in non-UTF8 consoles"""
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "SecretPw123!")
    # Must run without throwing UnicodeEncodeError or any other exception
    seed_users.seed()

    db = TestSessionLocal()
    assert db.query(User).filter(User.username == "omar").first() is not None
    db.close()


def test_bcrypt_password_limit_is_one_shared_constant():
    """The 72-byte limit is a single constant, not an inline literal in two files.

    Two truncation sites that each spell their own limit are two limits that
    drift: the seed script would hash bytes the login verifier does not read,
    and a password would stop matching the account it was created for.
    """
    assert auth_router.MAX_PASSWORD_BYTES == 72
    assert seed_users.MAX_PASSWORD_BYTES == 72
    assert seed_users.MAX_PASSWORD_BYTES is auth_router.MAX_PASSWORD_BYTES, (
        "seed_users must import the constant from routers.auth, not redefine it"
    )

    for path in ("routers/auth.py", "seed_users.py"):
        with open(path, "r", encoding="utf-8") as f:
            source = f.read()
        assert "MAX_PASSWORD_BYTES" in source, f"{path} must use the shared constant"
        assert "[:72]" not in source, f"{path} still truncates with an inline 72 literal"


def test_hash_password_refuses_to_truncate_a_long_password():
    """hash_password raises instead of storing a hash of the password's prefix.

    bcrypt 5 raises on anything over 72 bytes, so the only way a longer
    password could be stored at all is by silently cutting it - which is how
    "A"*72 and "A"*72+"extra" became the same credential.
    """
    with pytest.raises(seed_users.PasswordTooLongError) as excinfo:
        seed_users.hash_password("A" * 73)
    message = str(excinfo.value)
    assert "73" in message and "72" in message, "the error must state the length and the limit"
    assert "72 bytes" in message, "the error must say how to fix it"

    # The boundary itself is still a valid password: exactly 72 bytes hashes.
    hashed = seed_users.hash_password("A" * 72)
    assert hashed.startswith("$2b$")
    assert bcrypt.checkpw(b"A" * 72, hashed.encode("utf-8"))

    # Bytes, not characters: 40 two-byte characters are 80 bytes and must be
    # refused even though the string is only 40 long.
    with pytest.raises(seed_users.PasswordTooLongError):
        seed_users.hash_password("ب" * 40)
    assert seed_users.hash_password("ب" * 36).startswith("$2b$")


def test_seed_rejects_an_overlong_password_before_writing_anything(monkeypatch):
    """A too-long SEED_*_PASSWORD names the variable to fix and creates no user.

    Nothing may be written first: a half-seeded database plus a generic
    "[ERROR] Seeding failed" line leaves the operator guessing which of the
    three variables was wrong.
    """
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "A" * 80)
    monkeypatch.delenv("SEED_OMAR_PASSWORD", raising=False)
    monkeypatch.delenv("SEED_MARIAM_PASSWORD", raising=False)

    with pytest.raises(seed_users.PasswordTooLongError) as excinfo:
        seed_users.seed()

    message = str(excinfo.value)
    assert "SEED_ADMIN_PASSWORD" in message, "the error must name the variable to change"
    assert "80" in message and "72" in message
    assert "seed_users.py" in message, "the error must say what to run again"

    db = TestSessionLocal()
    assert db.query(User).count() == 0, "no user may be created from a refused password"
    db.close()

    # Exactly at the limit it seeds normally.
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "B" * 72)
    seed_users.seed()
    db = TestSessionLocal()
    assert db.query(User).filter(User.username == "omar").first() is not None
    db.close()


def test_rate_limiting_login_and_notifications():
    """Verify slowapi rate limits: login (5/min), file uploads (5/min), and push notifications (1/min)"""
    client = TestClient(app)
    dependencies.limiter.reset()

    # 1. Login rate limit (5 allowed per minute, 6th rejected with 429)
    for _ in range(5):
        res = client.post("/api/auth/login", data={"username": "nonexistent", "password": "any"})
        assert res.status_code == 401

    res_blocked = client.post("/api/auth/login", data={"username": "nonexistent", "password": "any"})
    assert res_blocked.status_code == 429, "6th login attempt must be rate-limited with HTTP 429"

    # Reset limiter for next test
    dependencies.limiter.reset()

    # 2. File uploads rate limit (5 allowed per minute, 6th rejected with 429)
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "admin", "role": "admin", "is_admin": True}
    try:
        dummy_excel = io.BytesIO(b"\x50\x4b\x03\x04\x00\x00\x00\x00")
        for _ in range(5):
            res_up = client.post(
                "/upload",
                files={"file": ("rate_test.xlsx", io.BytesIO(dummy_excel.getvalue()), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
            )
            assert res_up.status_code in (200, 400)

        res_up_blocked = client.post(
            "/upload",
            files={"file": ("rate_test.xlsx", io.BytesIO(dummy_excel.getvalue()), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
        )
        assert res_up_blocked.status_code == 429, "6th file upload attempt must be rate-limited with HTTP 429"
    finally:
        dependencies.limiter.reset()
        app.dependency_overrides.clear()

    # 3. Push notifications rate limit (1 allowed per minute, 2nd rejected with 429)
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "admin", "role": "admin", "is_admin": True}
    try:
        res1 = client.post("/notifications/send", json={"title": "Notice 1", "body": "Body 1"})
        assert res1.status_code == 200

        res2 = client.post("/notifications/send", json={"title": "Notice 2", "body": "Body 2"})
        assert res2.status_code == 429, "2nd notification send within 1 minute must be rate-limited with HTTP 429"
    finally:
        app.dependency_overrides.clear()
        dependencies.limiter.reset()


def test_session_expiry_reduced_to_30_days(monkeypatch):
    """Verify 'Remember Me' session duration is reduced to 30 days (2,592,000s) instead of 10 years"""
    from routers.auth import REMEMBER_ME_SECONDS
    assert REMEMBER_ME_SECONDS == 2_592_000, "REMEMBER_ME_SECONDS must be exactly 30 days (2,592,000s)"

    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"testpass123", salt).decode("utf-8")
    db = TestSessionLocal()
    user = User(username="expiry_user", password_hash=pw_hash)
    db.add(user)
    db.commit()
    db.close()

    client = TestClient(app)
    res = client.post("/api/auth/login", data={"username": "expiry_user", "password": "testpass123", "remember_me": True})
    assert res.status_code == 200
    set_cookie = res.headers.get("set-cookie", "")
    assert "max-age=2592000" in set_cookie.lower()


def test_login_timing_attack_mitigation():
    """Verify non-existent username and >72 byte passwords execute dummy bcrypt safely and return 401 without oracle"""
    client = TestClient(app, raise_server_exceptions=False)
    dependencies.limiter.reset()

    # Create real user
    salt = bcrypt.gensalt()
    pw_hash = bcrypt.hashpw(b"validpass123", salt).decode("utf-8")
    db = TestSessionLocal()
    db.add(User(username="timing_tester", password_hash=pw_hash))
    db.commit()
    db.close()

    # 1. Non-existent username
    res = client.post("/api/auth/login", data={"username": "completely_nonexistent_user", "password": "some_password"})
    assert res.status_code == 401
    assert res.json() == {"detail": "Invalid username or password"}

    # 2. Long password (>72 bytes) on existing user must NOT crash with 500
    long_pw = "A" * 100
    res_exist_long = client.post("/api/auth/login", data={"username": "timing_tester", "password": long_pw})
    assert res_exist_long.status_code == 401, "Long password on existing user must return 401, not 500"

    # 3. Long password (>72 bytes) on non-existing user must return identical 401
    res_fake_long = client.post("/api/auth/login", data={"username": "no_such_user_123", "password": long_pw})
    assert res_fake_long.status_code == 401, "Long password on fake user must return 401"
    assert res_exist_long.json() == res_fake_long.json()


def test_login_still_accepts_a_seventy_two_byte_password_and_rejects_no_length():
    """Login truncates, it does not reject on length - a length check is an oracle.

    A 401 for "password too long" would tell an attacker which guesses landed
    near the 72-byte boundary, and distinguish an existing user's password from
    a non-existent account. Both must stay a constant-shaped 401.
    """
    client = TestClient(app, raise_server_exceptions=False)
    dependencies.limiter.reset()

    salt = bcrypt.gensalt()
    db = TestSessionLocal()
    db.add(User(username="limit_tester", password_hash=bcrypt.hashpw(b"x" * 72, salt).decode("utf-8")))
    db.commit()
    db.close()

    # A password of exactly the limit still logs in - the truncation must not
    # have turned into an off-by-one rejection.
    res_exact = client.post("/api/auth/login", data={"username": "limit_tester", "password": "x" * 72})
    assert res_exact.status_code == 200, "a 72-byte password must still work"

    # Over the limit, the answer is not a special one: the same password with
    # extra bytes past the limit still logs in (bcrypt reads only the first 72
    # bytes - the collision this guard documents), and a longer *wrong* password
    # is just as wrong as a short one.
    res_long_same = client.post(
        "/api/auth/login", data={"username": "limit_tester", "password": "x" * 72 + "ignored-tail"}
    )
    assert res_long_same.status_code == 200, (
        "login must not reject a password for being over 72 bytes"
    )

    res_long_wrong = client.post(
        "/api/auth/login", data={"username": "limit_tester", "password": "y" * 100}
    )
    assert res_long_wrong.status_code == 401
    assert res_long_wrong.json() == {"detail": "Invalid username or password"}

    # ...and the same body as for a username that does not exist, so neither the
    # length nor the truncation can be used to tell the two apart.
    res_fake = client.post(
        "/api/auth/login", data={"username": "no_such_limit_user", "password": "y" * 100}
    )
    assert res_fake.status_code == 401
    assert res_fake.json() == res_long_wrong.json()

    # verify_password keeps returning a plain False on a long wrong password
    # instead of raising, which is what keeps it off the 500 path.
    assert auth_router.verify_password("y" * 100, bcrypt.hashpw(b"x" * 72, salt).decode("utf-8")) is False
    assert auth_router.verify_password("x" * 72, bcrypt.hashpw(b"x" * 72, salt).decode("utf-8")) is True


def test_rbac_admin_guards():
    """Verify admin-only guards on push notification send and file deletion endpoints"""
    client = TestClient(app)

    # 1. Non-admin user calling /notifications/send -> 403 Forbidden
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 2, "username": "regular_user", "role": "user", "is_admin": False}
    res_send_denied = client.post("/notifications/send", json={"title": "Test", "body": "Body"})
    assert res_send_denied.status_code == 403, "Non-admin user must receive 403 on /notifications/send"

    # The bare path is the only notification path: /api/notifications/send is
    # not served (a second path would be a second rate-limit bucket).
    dependencies.limiter.reset()
    res_api_send_missing = client.post("/api/notifications/send", json={"title": "Test", "body": "Body"})
    assert res_api_send_missing.status_code == 404, "/api/notifications/send must not be served"

    # 2. Non-admin user calling DELETE /upload/files/1 -> 403 Forbidden
    res_del_shipment_denied = client.delete("/upload/files/1")
    assert res_del_shipment_denied.status_code == 403, "Non-admin user must receive 403 on /upload/files/{id}"

    # 3. Non-admin user calling DELETE /payments/files/1 -> 403 Forbidden
    res_del_payment_denied = client.delete("/payments/files/1")
    assert res_del_payment_denied.status_code == 403, "Non-admin user must receive 403 on /payments/files/{id}"

    # 4. Admin user calling the same endpoints is authorized (e.g. 404 for non-existent file rather than 403)
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "admin_user", "role": "admin", "is_admin": True}
    res_del_shipment_admin = client.delete("/upload/files/99999")
    assert res_del_shipment_admin.status_code == 404, "Admin should pass authorization check (returning 404 for missing file)"

    res_del_payment_admin = client.delete("/payments/files/99999")
    assert res_del_payment_admin.status_code == 404, "Admin should pass authorization check (returning 404 for missing file)"

    # And the admin passes the broadcast guard on the real path: 200, not
    # 403/401. Subscriptions are cleared first so the background fan-out has
    # nothing to push - it then depends on no rows left by other tests.
    from database import PushSubscription
    db = TestSessionLocal()
    db.query(PushSubscription).delete()
    db.commit()
    db.close()
    dependencies.limiter.reset()
    res_send_admin = client.post("/notifications/send", json={"title": "Test", "body": "Body"})
    assert res_send_admin.status_code == 200, "Admin must be authorized on /notifications/send"

    app.dependency_overrides.clear()


def test_async_push_broadcast():
    """Verify push notification send does not block synchronously and queues background task"""
    from database import PushSubscription
    db = TestSessionLocal()
    db.add(PushSubscription(endpoint="https://push.example.com/sub1", p256dh="key1", auth="auth1"))
    db.add(PushSubscription(endpoint="https://push.example.com/sub2", p256dh="key2", auth="auth2"))
    db.commit()
    db.close()

    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "admin_user", "role": "admin", "is_admin": True}
    dependencies.limiter.reset()
    client = TestClient(app)

    res = client.post("/notifications/send", json={"title": "Broadcast Test", "body": "Async check"})
    assert res.status_code == 200
    assert "2 subscribers" in res.json()["message"]
    app.dependency_overrides.clear()


def test_upload_disk_cleanup_on_success():
    """Verify successful Excel uploads delete temporary files from disk (vuln 11 disk exhaustion)"""
    import pandas as pd
    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "uploader", "role": "admin", "is_admin": True}
    dependencies.limiter.reset()

    # Generate valid Excel bytes
    excel_io = io.BytesIO()
    df = pd.DataFrame([{"الكود": "CLEANUP_01", "العميل": "ClientClean", "الحالة": "جديد", "قيمة الطرد": 100, "الرسوم": 10}])
    df.to_excel(excel_io, index=False)
    excel_io.seek(0)

    files_before = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    res = client.post(
        "/upload",
        files={"file": ("cleanup_test.xlsx", excel_io, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}
    )
    assert res.status_code == 200
    assert res.json()["status"] == "success"

    # Temporary file must NOT linger in uploads directory
    files_after = set(os.listdir("uploads")) if os.path.exists("uploads") else set()
    assert files_after == files_before, f"Temporary upload file must be deleted upon success, leaked: {files_after - files_before}"
    app.dependency_overrides.clear()


def test_batched_crud_deduplication():
    """Verify crud.save_upload uses batched duplicate checks without loading full table"""
    import crud
    from database import Shipment
    db = TestSessionLocal()

    # Seed 3 existing shipments
    for code in ["CODE_A", "CODE_B", "CODE_C"]:
        db.add(Shipment(shipment_code=code, status="جديد"))
    db.commit()

    # Prepare upload data with 1 existing code and 2 new codes
    upload_data = [
        {"الكود": "CODE_A", "الحالة": "جديد", "العميل": "A"},  # duplicate
        {"الكود": "CODE_D", "الحالة": "جديد", "العميل": "D"},  # new
        {"الكود": "CODE_E", "الحالة": "جديد", "العميل": "E"},  # new
        {"الكود": "CODE_D", "الحالة": "جديد", "العميل": "D_repeat"},  # duplicate within batch
    ]

    result = crud.save_upload(db, "test_batch.xlsx", upload_data)
    assert result["inserted"] == 2
    assert result["skipped_duplicates"] == 2
    db.close()


def test_bounded_pydantic_and_query_limits():
    """Verify limit query parameter enforces le=100 and Pydantic models enforce max lengths"""
    db = TestSessionLocal()
    if db.query(User).filter(User.id == 1).first() is None:
        db.add(User(id=1, username="tester", password_hash="x", role="admin", is_admin=True))
        db.commit()
    db.close()

    client = TestClient(app)
    app.dependency_overrides[dependencies.get_current_user] = lambda: {"id": 1, "username": "tester", "role": "admin", "is_admin": True}

    # 1. limit > 100 on /shipments returns 422
    res_limit_too_high = client.get("/shipments?limit=101")
    assert res_limit_too_high.status_code == 422

    # limit <= 100 succeeds
    res_limit_ok = client.get("/shipments?limit=100")
    assert res_limit_ok.status_code == 200

    # 2. Pydantic bounds on NoteCreate (title > 255 chars rejected)
    long_title = "A" * 256
    res_note_too_long = client.post("/api/notes", json={"title": long_title})
    assert res_note_too_long.status_code == 422

    # Negative audio duration rejected
    res_note_neg_dur = client.post("/api/notes", json={"title": "Valid Title", "audio_duration": -5.0})
    assert res_note_neg_dur.status_code == 422

    # Valid note accepted
    res_note_valid = client.post("/api/notes", json={"title": "Valid Note", "audio_duration": 12.5})
    assert res_note_valid.status_code == 200

    # 3. Pydantic bounds on ContentItemCreate (title > 255 chars rejected)
    res_content_too_long = client.post("/api/content", json={"date": "2026-01-01", "title": long_title})
    assert res_content_too_long.status_code == 422

    app.dependency_overrides.clear()


def test_pinned_requirements_and_no_passlib():
    """Verify requirements.txt has no unpinned packages, includes slowapi, and removed passlib"""
    with open("requirements.txt", "r", encoding="utf-8") as f:
        req_lines = [line.strip() for line in f if line.strip() and not line.startswith("#")]

    assert "passlib" not in "".join(req_lines), "passlib must be removed from requirements.txt"
    assert any(line.startswith("slowapi==") for line in req_lines), "slowapi must be pinned in requirements.txt"
    
    # Every package line must have '=='
    for line in req_lines:
        assert "==" in line, f"Package requirement '{line}' must be pinned with exact version (==)"


def _csp_directives(csp):
    """Parse a Content-Security-Policy header into {directive: [tokens]}."""
    directives = {}
    for chunk in csp.split(";"):
        name, _, values = chunk.strip().partition(" ")
        if name:
            directives[name] = values.split()
    return directives


def test_swagger_docs_csp_compatibility():
    """The docs pages render under their own policy, verified against the HTML.

    Updated for the split policy. The old shape - two substring checks that
    "https://cdn.jsdelivr.net" and "https://fastapi.tiangolo.com" appear
    somewhere in one global CSP - is exactly what a global policy could
    satisfy and what a per-page allowlist must be verified differently: a
    substring can be satisfied by any directive, so it says nothing about
    whether the directive that governs a given element actually allows it.
    This test now reads each docs page, extracts every script/link/style
    reference the template emits, and checks it against the directive that
    governs that element - the CDN scripts and stylesheets, the favicon image,
    the inline blocks (SwaggerUIBundle(), ReDoc's body style, the OAuth2
    redirect page), and the runtime fetch of the schema - then pins the
    allowlist to the exact set of origins those pages load. The two origins
    the old test named are still asserted, inside that exact set.
    """
    client = TestClient(app)

    for path in ("/docs", "/redoc", "/docs/oauth2-redirect"):
        res = client.get(path)
        assert res.status_code == 200, path
        csp = res.headers["content-security-policy"]
        directives = _csp_directives(csp)

        # Every element the template emits must be permitted by the directive
        # that governs it.
        for tag, attrs in re.findall(r"<(script|link|style)([^>]*)>", res.text):
            url = re.search(r'(?:src|href)="([^"]+)"', attrs)
            if url:
                parsed = urlsplit(url.group(1))
                directive = (
                    "script-src" if tag == "script"
                    else "style-src" if "stylesheet" in attrs
                    else "img-src"
                )
                origin = f"{parsed.scheme}://{parsed.netloc}"
                assert origin in directives[directive], (
                    f"{path}: {url.group(1)} is blocked by {directive}"
                )
            else:
                # A script or style block with no source: inline by definition.
                inline_directive = "script-src" if tag == "script" else "style-src"
                assert "'unsafe-inline'" in directives[inline_directive], (
                    f"{path}: the template's inline <{tag}> is blocked by {inline_directive}"
                )

        # Swagger UI fetches the schema at runtime, from this same origin.
        assert "'self'" in directives["connect-src"], path

    # The allowlist is exactly what these pages load - nothing else. The old
    # global policy named the frontend's own origins in connect-src, which is
    # what made it a global policy rather than a docs allowlist.
    docs_csp = client.get("/docs").headers["content-security-policy"]
    allowed = {
        token
        for directive in ("script-src", "style-src", "img-src", "connect-src", "font-src")
        for token in _csp_directives(docs_csp)[directive]
        if "://" in token
    }
    assert allowed == {
        "https://cdn.jsdelivr.net",       # swagger-ui.css / swagger-ui-bundle.js / redoc.standalone.js
        "https://fastapi.tiangolo.com",   # the favicon both pages link
        "https://fonts.googleapis.com",    # ReDoc's stylesheet
        "https://fonts.gstatic.com",      # the font files that stylesheet fetches
    }


def test_alembic_migrations_chain():
    """Verify Alembic migration chain contains baseline, 002 auth, 003 formula COGS, and 004 audit hardening"""
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    cfg = Config("alembic.ini")
    script = ScriptDirectory.from_config(cfg)
    heads = script.get_heads()
    assert heads == ["004_audit_hardening_and_indexes"]
    revisions = {rev.revision for rev in script.walk_revisions()}
    assert {
        "001_baseline",
        "002_user_roles_and_auth",
        "003_formula_cogs_tables",
        "004_audit_hardening_and_indexes",
    }.issubset(revisions)


# ============================================================================
# Task 1 — admin recovery and deliberate session invalidation
# ============================================================================
REPO_ROOT = os.path.dirname(os.path.abspath(__file__))


def _load_module(name, relative_path):
    """Load a module from a file path that is not on sys.path (scripts/, alembic/versions/)."""
    path = os.path.join(REPO_ROOT, relative_path)
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _migration_002():
    return _load_module(
        "migration_002_under_test",
        os.path.join("alembic", "versions", "20261007_002_user_roles_and_auth.py"),
    )


def _sqlite_migration_engine(tmp_path, name="migration.sqlite3"):
    """A real file-backed SQLite engine, so the DDL under test really executes."""
    engine = create_engine(f"sqlite:///{(tmp_path / name).as_posix()}")
    return engine


def _create_pre_002_schema(engine):
    """users / user_sessions / push_subscriptions as they existed before revision 002.

    users has no role or is_admin column - that is the state 002 has to add columns to.
    user_sessions holds a plaintext uuid4 row plus a SHA-256 hash row.
    """
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, username TEXT, password_hash TEXT)"
        ))
        conn.execute(text(
            "CREATE TABLE user_sessions ("
            " token VARCHAR(64) PRIMARY KEY, user_id INTEGER NOT NULL,"
            " created_at DATETIME, expires_at DATETIME NOT NULL,"
            " FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE)"
        ))
        conn.execute(text(
            "CREATE TABLE push_subscriptions ("
            " id INTEGER PRIMARY KEY, endpoint VARCHAR, p256dh VARCHAR NOT NULL,"
            " auth VARCHAR NOT NULL, created_at DATETIME)"
        ))
        conn.execute(text(
            "INSERT INTO users (id, username, password_hash) VALUES (1, 'omar', 'hash')"
        ))
        conn.execute(text(
            "INSERT INTO user_sessions (token, user_id, expires_at) VALUES"
            " ('legacy-plaintext-uuid4-row', 1, '2026-01-01'),"
            " ('%s', 1, '2026-01-01')" % ("a" * 64)
        ))


def _column_names(engine, table_name):
    with engine.connect() as conn:
        return [column["name"] for column in inspect(conn).get_columns(table_name)]


def _table_names(engine):
    with engine.connect() as conn:
        return sorted(inspect(conn).get_table_names())


def test_promote_admin_grants_admin_and_passes_require_admin():
    """A pre-migration user (role='user', is_admin=False) must be recoverable, then pass require_admin"""
    # 1. Reproduce the audited defect: a user that already existed before migration 002.
    original_hash = bcrypt.hashpw(b"omarpassword123", bcrypt.gensalt()).decode("utf-8")
    db = TestSessionLocal()
    db.add(User(username="omar", password_hash=original_hash, role="user", is_admin=False))
    db.commit()
    db.close()

    client = TestClient(app)
    login_res = client.post("/api/auth/login", data={"username": "omar", "password": "omarpassword123"})
    assert login_res.status_code == 200
    cookies = {"session_token": login_res.cookies["session_token"]}

    # The real auth path agrees the user exists but has no admin privileges (the 403s).
    me_before = client.get("/api/auth/me", cookies=cookies)
    assert me_before.status_code == 200
    assert me_before.json() == {"id": 1, "username": "omar", "role": "user", "is_admin": False}
    assert client.delete("/upload/files/1", cookies=cookies).status_code == 403
    assert client.delete("/payments/files/1", cookies=cookies).status_code == 403
    dependencies.limiter.reset()
    assert client.post("/notifications/send", json={"title": "t", "body": "b"}, cookies=cookies).status_code == 403

    # 2. Recovery: the script's session-scoped function promotes that user.
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))
    db = TestSessionLocal()
    message = promote_admin.promote_user(db, "omar")
    db.close()
    assert "user 'omar' is now admin" in message

    db = TestSessionLocal()
    promoted = db.query(User).filter(User.username == "omar").first()
    assert promoted.role == "admin"
    assert promoted.is_admin is True
    assert promoted.password_hash == original_hash, "promote_admin must never touch the password"
    db.close()

    # 3. The SAME session cookie now passes require_admin on the previously blocked endpoints.
    me_after = client.get("/api/auth/me", cookies=cookies)
    assert me_after.json() == {"id": 1, "username": "omar", "role": "admin", "is_admin": True}
    dependencies.limiter.reset()
    assert client.post("/notifications/send", json={"title": "t", "body": "b"}, cookies=cookies).status_code == 200
    assert client.delete("/upload/files/99999", cookies=cookies).status_code == 404
    assert client.delete("/payments/files/99999", cookies=cookies).status_code == 404


def test_promote_admin_is_idempotent_and_rejects_unknown_username():
    """Promoting an existing admin is a no-op success; an unknown username raises with a clear message"""
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))

    db = TestSessionLocal()
    db.add(User(username="mariam", password_hash=bcrypt.hashpw(b"mariampw123", bcrypt.gensalt()).decode("utf-8")))
    db.commit()
    db.close()

    db = TestSessionLocal()
    first = promote_admin.promote_user(db, "mariam")
    db.close()
    assert "user 'mariam' is now admin" in first

    db = TestSessionLocal()
    second = promote_admin.promote_user(db, "mariam")
    db.close()
    assert "already admin" in second

    db = TestSessionLocal()
    mariam = db.query(User).filter(User.username == "mariam").first()
    assert mariam.role == "admin" and mariam.is_admin is True
    db.close()

    with pytest.raises(promote_admin.UserNotFoundError) as excinfo:
        db = TestSessionLocal()
        try:
            promote_admin.promote_user(db, "ghost_user")
        finally:
            db.close()
    assert "ghost_user" in str(excinfo.value)
    assert "promote_admin.py --list" in str(excinfo.value)


def test_promote_admin_cli_end_to_end(tmp_path):
    """The operator-facing CLI: --list shows roles, promoting exits 0, unknown user exits non-zero"""
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))
    script_path = os.path.join(REPO_ROOT, "scripts", "promote_admin.py")

    # Real file-backed SQLite database so the subprocess sees the committed rows.
    db_url = f"sqlite:///{(tmp_path / 'promote_admin.sqlite3').as_posix()}"
    engine = create_engine(db_url)
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    original_hash = bcrypt.hashpw(b"cli_user_password", bcrypt.gensalt()).decode("utf-8")
    db.add(User(username="omar", password_hash=original_hash, role="user", is_admin=False))
    db.commit()
    db.close()

    env = dict(os.environ, DATABASE_URL=db_url)

    def run(*args):
        return subprocess.run(
            [sys.executable, script_path, *args],
            cwd=str(tmp_path),
            env=env,
            capture_output=True,
            text=True,
        )

    # --list reports every user and its role.
    listed = run("--list")
    assert listed.returncode == 0, listed.stderr
    assert "omar" in listed.stdout
    assert "user" in listed.stdout
    assert "admin" not in listed.stdout

    # Unknown username -> non-zero exit with a clear message.
    missing = run("ghost")
    assert missing.returncode == 1, "an unknown username is exit 1 (user not found), not an environment error"
    assert "ghost" in missing.stdout + missing.stderr

    # Promote -> exit 0 and the documented success line.
    promoted = run("omar")
    assert promoted.returncode == 0, promoted.stderr
    assert "user 'omar' is now admin" in promoted.stdout

    # Re-running is an idempotent success, still exit 0.
    again = run("omar")
    assert again.returncode == 0, again.stderr
    assert "already admin" in again.stdout

    # The database really changed, and only the privilege columns did.
    db = Session()
    omar = db.query(User).filter(User.username == "omar").first()
    assert omar.role == "admin"
    assert omar.is_admin is True
    assert omar.password_hash == original_hash
    db.close()
    engine.dispose()


def test_promote_admin_cli_reports_a_schema_error_distinctly(tmp_path):
    """A database with no users table is an environment error: exit 3, with a hint.

    This is not "that user does not exist" (exit 1) - the schema is missing - so it
    must get its own exit code, or a scripted caller cannot tell the two apart.
    """
    script_path = os.path.join(REPO_ROOT, "scripts", "promote_admin.py")
    empty_db = f"sqlite:///{(tmp_path / 'empty.sqlite3').as_posix()}"
    env = dict(os.environ, DATABASE_URL=empty_db)

    result = subprocess.run(
        [sys.executable, script_path, "omar"],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3, (result.returncode, result.stdout, result.stderr)
    assert "[ERROR] Could not promote 'omar'" in result.stdout
    assert "run_migrations.py" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_promote_admin_promotes_writes_no_transaction_when_already_admin(tmp_path):
    """Promoting an existing admin must be a read-only no-op.

    Proven with a real SQLite database and a real sessionmaker: after_commit is a real
    SQLAlchemy event that fires once per committed transaction, so it distinguishes
    "returned without committing" from "committed". A re-run must not open a write
    transaction at all.
    """
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))

    engine = create_engine(f"sqlite:///{(tmp_path / 'already_admin.sqlite3').as_posix()}")
    try:
        Base.metadata.create_all(bind=engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        db.add(User(username="mariam", password_hash="h" * 60, role="admin", is_admin=True))
        db.commit()
        db.close()

        commits = []
        event.listen(Session, "after_commit", lambda session: commits.append(1))

        db = Session()
        message = promote_admin.promote_user(db, "mariam")
        db.close()
        assert "already admin" in message
        assert commits == [], "promoting an existing admin must not commit"

        # The row is still admin, and its password hash was never touched.
        db = Session()
        mariam = db.query(User).filter_by(username="mariam").first()
        assert mariam.role == "admin" and mariam.is_admin is True
        assert mariam.password_hash == "h" * 60
        db.close()
    finally:
        engine.dispose()


def test_promote_admin_promotes_writes_a_transaction_when_promoting(tmp_path):
    """Positive control for the no-write test: a real promotion does commit."""
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))

    engine = create_engine(f"sqlite:///{(tmp_path / 'needs_promote.sqlite3').as_posix()}")
    try:
        Base.metadata.create_all(bind=engine)
        Session = sessionmaker(bind=engine)
        db = Session()
        db.add(User(username="omar", password_hash="h" * 60, role="user", is_admin=False))
        db.commit()
        db.close()

        commits = []
        event.listen(Session, "after_commit", lambda session: commits.append(1))

        db = Session()
        message = promote_admin.promote_user(db, "omar")
        db.close()
        assert "user 'omar' is now admin" in message
        assert commits == [1], "a real promotion must commit the change"
    finally:
        engine.dispose()


def test_promote_admin_list_reports_a_usable_error_when_schema_is_missing(monkeypatch, capsys):
    """--list must not dump a traceback on an operator whose database has no tables yet"""
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))

    class _SchemaMissingSession:
        def query(self, *args):
            raise RuntimeError("no such table: users")

        def close(self):
            pass

    monkeypatch.setattr(promote_admin, "SessionLocal", _SchemaMissingSession)

    assert promote_admin.main(["--list"]) == 3
    out = capsys.readouterr().out
    assert "[ERROR] Could not list users" in out
    assert "run_migrations.py" in out
    assert "Traceback" not in out


def test_promote_admin_survives_a_session_that_cannot_be_built(monkeypatch, capsys):
    """A SessionLocal() that raises must not escape main() as a traceback.

    SessionLocal() construction happens against the real engine, so an unbound engine or
    a bad DATABASE_URL fails here - inside main(), not outside it.
    """
    promote_admin = _load_module("promote_admin_under_test", os.path.join("scripts", "promote_admin.py"))

    def _broken_session_factory():
        raise RuntimeError("misconfigured DATABASE_URL")

    monkeypatch.setattr(promote_admin, "SessionLocal", _broken_session_factory)

    for argv in (["--list"], ["omar"]):
        ret = promote_admin.main(argv)
        assert ret == 3, argv
        out = capsys.readouterr().out
        assert "[ERROR]" in out, argv
        assert "Traceback" not in out, argv


def test_seed_users_prints_recovery_hint_for_existing_user(monkeypatch, capsys):
    """An existing non-admin user gets an actionable promote_admin hint, never a silent skip"""
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", "RecoveryHintPw123!")
    original_hash = bcrypt.hashpw(b"existinguserpw", bcrypt.gensalt()).decode("utf-8")
    db = TestSessionLocal()
    db.add(User(username="omar", password_hash=original_hash, role="user", is_admin=False))
    db.commit()
    db.close()

    seed_users.seed()
    out = capsys.readouterr().out
    assert "[INFO] User 'omar' exists and is role='user'; run 'python scripts/promote_admin.py omar' to grant admin." in out

    db = TestSessionLocal()
    omar = db.query(User).filter(User.username == "omar").first()
    assert omar.password_hash == original_hash, "Seeding must still not overwrite the existing user"
    assert omar.role == "user" and omar.is_admin is False
    db.close()


def test_seed_users_script_exits_nonzero_on_an_overlong_password(tmp_path):
    """The CLI reports the over-long password and exits 1, without a traceback.

    The operator-facing path through `python seed_users.py` has to fail in a way
    a deploy script can both detect and read.
    """
    db_url = f"sqlite:///{(tmp_path / 'seed.sqlite3').as_posix()}"
    env = dict(os.environ, DATABASE_URL=db_url, SEED_ADMIN_PASSWORD="A" * 100)

    result = subprocess.run(
        [sys.executable, "seed_users.py"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    assert "SEED_ADMIN_PASSWORD" in result.stdout
    assert "72" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_migration_002_invalidates_every_preexisting_session_exactly_once(tmp_path):
    """The blanket DELETE runs, and is a no-op on a re-run.

    Every pre-existing session row must go, including one whose token happens to be 64
    characters long - the shape of a SHA-256 hash. A length-filtered DELETE would leave
    such a row behind while the migration still reported success, so the two rows below
    are chosen to make that failure visible.
    """
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, "invalidate.sqlite3")
    try:
        _create_pre_002_schema(engine)

        with engine.connect() as conn:
            assert migration.invalidate_legacy_sessions(conn) == 2
            conn.commit()
            assert conn.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar() == 0

        # Idempotent: re-running deletes zero rows and cannot log anybody out twice.
        with engine.connect() as conn:
            assert migration.invalidate_legacy_sessions(conn) == 0
            conn.commit()
            assert conn.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar() == 0

        # The users are untouched - only the sessions are gone.
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1
    finally:
        engine.dispose()


def test_migration_002_schema_probes_resolve_through_the_connection(tmp_path):
    """table_exists / column_exists must answer from the connection's own schema.

    These probes guard the upgrade() critical path: if column_exists() wrongly reports
    True for a column that is not there, upgrade() prints "users table already exists"
    and silently never adds role/is_admin, which is unrecoverable.
    """
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, "probes.sqlite3")
    try:
        _create_pre_002_schema(engine)
        with engine.connect() as conn:
            assert migration.table_exists(conn, "users") is True
            assert migration.table_exists(conn, "user_sessions") is True
            assert migration.table_exists(conn, "no_such_table") is False
            # The pre-002 users table has neither column, and both probes must agree.
            assert migration.column_exists(conn, "users", "role") is False
            assert migration.column_exists(conn, "users", "is_admin") is False
            assert migration.column_exists(conn, "users", "username") is True
            # A column on a table that does not exist is False, not an error.
            assert migration.column_exists(conn, "no_such_table", "role") is False
    finally:
        engine.dispose()


def _run_downgrade_on_real_sqlite(tmp_path, name="downgrade.sqlite3"):
    """Run migration 002's downgrade() under the real alembic machinery.

    No stub and no recorded op calls: a real MigrationContext is configured against a
    real SQLite engine and real alembic Operations are installed, so op.drop_column
    executes actual ALTER TABLE DDL. Whatever downgrade() does is what the database ends
    up with.
    """
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, name)
    _create_pre_002_schema(engine)
    # Put users into the post-002 state: role / is_admin added.
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE users ADD COLUMN role VARCHAR NOT NULL DEFAULT 'user'"))
        conn.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0"))

    tables_before = _table_names(engine)
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            # downgrade() must return normally instead of raising: alembic runs a
            # migration inside a transaction, so a raise after the DDL would roll the
            # drops back and leave the operator believing the reversal happened.
            assert migration.downgrade() is None

    return engine, tables_before


def test_migration_002_downgrade_drops_only_the_columns_and_keeps_the_tables(tmp_path):
    """downgrade() reverses the columns and returns, leaving the three tables intact."""
    engine, tables_before = _run_downgrade_on_real_sqlite(tmp_path)
    try:
        # The columns this revision added are gone from the real schema.
        assert _column_names(engine, "users") == ["id", "username", "password_hash"]
        # The tables survive - they may predate revision 002 (Base.metadata.create_all).
        assert _table_names(engine) == tables_before
        assert "user_sessions" in tables_before and "push_subscriptions" in tables_before
    finally:
        engine.dispose()


def test_migration_002_downgrade_is_safe_to_re_run(tmp_path):
    """Re-running downgrade() is a no-op: nothing raised, nothing further dropped."""
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, "downgrade_rerun.sqlite3")
    try:
        _create_pre_002_schema(engine)
        # users still has role / is_admin, so the first run has real work to do.
        with engine.begin() as conn:
            conn.execute(text("ALTER TABLE users ADD COLUMN role VARCHAR NOT NULL DEFAULT 'user'"))
            conn.execute(text("ALTER TABLE users ADD COLUMN is_admin BOOLEAN NOT NULL DEFAULT 0"))

        tables_before = _table_names(engine)

        for run in ("first", "second"):
            with engine.begin() as conn:
                context = MigrationContext.configure(conn)
                with Operations.context(context):
                    assert migration.downgrade() is None
            assert _column_names(engine, "users") == ["id", "username", "password_hash"], run
            assert _table_names(engine) == tables_before, run
    finally:
        engine.dispose()


def test_migration_002_downgrade_leaves_a_database_without_users_alone(tmp_path):
    """A database with no users table is not an error and produces no DDL."""
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, "downgrade_empty.sqlite3")
    try:
        with engine.begin() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                assert migration.downgrade() is None
        assert _table_names(engine) == []
    finally:
        engine.dispose()


def _run_upgrade_on_real_sqlite(tmp_path, name="upgrade.sqlite3"):
    """Run migration 002's upgrade() under the real alembic machinery.

    The mirror of _run_downgrade_on_real_sqlite: a real MigrationContext is
    configured against a real SQLite engine and real alembic Operations are
    installed, so op.create_table / op.add_column execute actual ALTER TABLE DDL
    and invalidate_legacy_sessions' DELETE really runs. Whatever upgrade() does
    is what the database ends up with.

    upgrade() itself needs this treatment because its helpers are also invoked
    directly by other tests in this file - testing them alone leaves the call
    inside upgrade() uncovered, and a deleted call there is invisible.
    """
    migration = _migration_002()
    engine = _sqlite_migration_engine(tmp_path, name)
    _create_pre_002_schema(engine)
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            migration.upgrade()
    return engine


def test_migration_002_upgrade_adds_the_role_columns_and_invalidates_every_session(tmp_path, capsys):
    """Through upgrade(): a pre-002 users table gains role / is_admin and every session goes.

    The plan's acceptance criteria, driven the way the operator's deploy drives
    them. Deleting the invalidate_legacy_sessions(conn) call from upgrade() must
    fail this test - the schema assertions below are what that call is the only
    thing that can satisfy.
    """
    engine = _run_upgrade_on_real_sqlite(tmp_path)
    try:
        assert _column_names(engine, "users") == ["id", "username", "password_hash", "role", "is_admin"]

        # The defaults are real: a user created after the migration gets the same
        # non-privileged values as the one that already existed.
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO users (id, username, password_hash) VALUES (2, 'laila', 'hash')"))
        with engine.connect() as conn:
            rows = [tuple(row) for row in conn.execute(text("SELECT role, is_admin FROM users ORDER BY id"))]
        assert rows == [("user", 0), ("user", 0)]

        # The pre-existing session rows are gone - they hold a plaintext uuid4
        # token that get_current_user can no longer match - and upgrade() says so.
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar() == 0
        assert "Invalidated 2 pre-existing session row(s)" in capsys.readouterr().out

        # Only the sessions went: the users and the rest of the schema survive.
        assert _table_names(engine) == ["push_subscriptions", "user_sessions", "users"]
    finally:
        engine.dispose()


def test_migration_002_upgrade_is_safe_to_re_run(tmp_path, capsys):
    """A second upgrade() adds no columns and invalidates nothing.

    The plan's idempotency criterion. The schema assertions catch a duplicated
    add_column; the reported count is the only observable that shows the second
    DELETE found an empty table instead of deleting a user's live session.
    """
    engine = _run_upgrade_on_real_sqlite(tmp_path, "upgrade_rerun.sqlite3")
    try:
        columns_after_first_run = _column_names(engine, "users")
        tables_after_first_run = _table_names(engine)
        capsys.readouterr()

        with engine.begin() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                _migration_002().upgrade()

        assert _column_names(engine, "users") == columns_after_first_run
        assert _table_names(engine) == tables_after_first_run
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1
            assert conn.execute(text("SELECT COUNT(*) FROM user_sessions")).scalar() == 0
        assert "Invalidated 0 pre-existing session row(s)" in capsys.readouterr().out
    finally:
        engine.dispose()


def _migration_001():
    return _load_module(
        "migration_001_under_test",
        os.path.join("alembic", "versions", "20260204_001_baseline_initial_tables.py"),
    )


def _run_baseline_upgrade_on_real_sqlite(tmp_path, name="baseline.sqlite3"):
    """Run migration 001's upgrade() under the real alembic machinery.

    001 is the revision that runs first on the live database, so its probes must
    answer from that connection. Running it here is also the regression test for
    them: SQLite has no information_schema, so restoring the raw query fails
    loudly instead of quietly answering from a schema this connection never sees.
    """
    engine = _sqlite_migration_engine(tmp_path, name)
    with engine.begin() as conn:
        context = MigrationContext.configure(conn)
        with Operations.context(context):
            _migration_001().upgrade()
    return engine


def test_migration_001_baseline_creates_the_schema_and_reruns_cleanly(tmp_path):
    """001 creates the whole baseline exactly once, and re-running changes nothing."""
    engine = _run_baseline_upgrade_on_real_sqlite(tmp_path)
    try:
        tables = _table_names(engine)
        assert tables == [
            "content_items",
            "notes",
            "payment_files",
            "payment_records",
            "shipments",
            "uploaded_files",
        ]
        # 001 predates auth: the users table is revision 002's to create.
        assert "users" not in tables

        with engine.begin() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                _migration_001().upgrade()

        assert _table_names(engine) == tables
        # A duplicated add_column is the failure mode a re-run could produce.
        names = _column_names(engine, "shipments")
        for column in ("is_deleted", "deleted_at", "نوع السعر"):
            assert names.count(column) == 1
    finally:
        engine.dispose()


def test_migration_001_baseline_adds_only_the_missing_columns_to_an_existing_table(tmp_path):
    """The "already exists" branch: the probes decide what gets ALTERed.

    shipments created with nothing but an id is a database that predates the
    soft-delete columns - the state the probes exist to recognise. upgrade() must
    add exactly the three missing columns and leave the table's own id alone.
    """
    engine = _sqlite_migration_engine(tmp_path, "baseline_partial.sqlite3")
    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE TABLE shipments (id INTEGER PRIMARY KEY)"))

        with engine.begin() as conn:
            context = MigrationContext.configure(conn)
            with Operations.context(context):
                _migration_001().upgrade()

        names = _column_names(engine, "shipments")
        assert names[0] == "id"
        for column in ("is_deleted", "deleted_at", "نوع السعر"):
            assert names.count(column) == 1
        assert "uploaded_files" in _table_names(engine)
    finally:
        engine.dispose()


# ============================================================================
# Task 2 — the rate limiter must key on the real client, not the proxy
# ============================================================================
# The suite below used to call /api/auth/login through TestClient, whose peer
# address is always "testclient" - a single address for every test in the file.
# That is what hid this bug: the limiter was keyed on get_remote_address, which
# on the deployed platform resolves to the platform router, so every user's login
# was throttled as one shared bucket. The tests below drive a real Request with an
# explicit peer and header, and the HTTP-level ones drive TestClient from one
# fixed peer that stands in for the router.
#
# The layer below the key function matters too: uvicorn's ProxyHeadersMiddleware
# runs before the app and can overwrite scope["client"] from X-Forwarded-For, so
# _through_proxy_headers() exists to run requests through the real middleware
# configured with whatever the launchers ship.

def _make_request(peer, forwarded_for=None):
    """A real starlette Request with an explicit peer and X-Forwarded-For."""
    headers = []
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode("latin-1")))
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/auth/login",
            "headers": headers,
            "client": peer,
        }
    )


# What uvicorn's --forwarded-allow-ips / gunicorn's forwarded_allow_ips setting
# must be set to by the shipped launchers, and why. '*' is the dangerous value:
# ProxyHeadersMiddleware then trusts every peer and copies the header's
# left-most entry - which the client writes - into scope["client"].
SHIPPED_FORWARDED_ALLOW_IPS = "127.0.0.1,::1"


def _launcher_forwarded_allow_ips():
    """The --forwarded-allow-ips value the shipped launchers actually pass."""
    shipped = set()
    for filename in ("Procfile", "Dockerfile"):
        with open(filename, "r", encoding="utf-8") as f:
            content = f.read()
        found = re.findall(r"--forwarded-allow-ips=([^\s\"']+)", content)
        assert len(found) == 1, f"{filename} must pass exactly one forwarded-header trust policy"
        shipped.add(found[0])
    assert len(shipped) == 1, f"both launchers must pass the same policy, got {shipped}"
    return shipped.pop()


def _through_proxy_headers(peer, forwarded_for, trusted_hosts):
    """Run a request through uvicorn's real ProxyHeadersMiddleware, as the
    launcher's --forwarded-allow-ips/--proxy-headers flags configure it, and
    return the resulting Request.

    This is the layer below the key function: whatever it writes into
    scope["client"] is the "peer" that get_client_key falls back to.
    """
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    async def noop_app(scope, receive, send):
        return None

    headers = []
    if forwarded_for is not None:
        headers.append((b"x-forwarded-for", forwarded_for.encode("latin-1")))
    scope = {
        "type": "http",
        "http_version": "1.1",
        "method": "POST",
        "path": "/api/auth/login",
        "raw_path": b"/api/auth/login",
        "headers": headers,
        "client": peer,
    }
    asyncio.run(ProxyHeadersMiddleware(noop_app, trusted_hosts=trusted_hosts)(scope, None, None))
    return Request(scope)


@pytest.mark.parametrize(
    "peer,forwarded_for,trusted_count,expected",
    [
        # No trusted proxy in front: X-Forwarded-For is attacker-controlled, so the
        # transport peer wins even when the header claims to be somebody else.
        (("10.0.0.9", 5000), "203.0.113.9", 0, "10.0.0.9"),
        (("10.0.0.9", 5000), "1.1.1.1, 203.0.113.9", 0, "10.0.0.9"),
        (("10.0.0.9", 5000), None, 0, "10.0.0.9"),
        # One trusted proxy: the address that hop observed wins over anything the
        # client wrote to its left. A request with no forwarded header at all does
        # not match the declared topology (a proxy was supposed to append one), so
        # it fails closed onto the non-rotatable bucket instead.
        (("10.0.0.9", 5000), "203.0.113.9", 1, "203.0.113.9"),
        (("10.0.0.9", 5000), "spoofed.example, 203.0.113.9", 1, "203.0.113.9"),
        (("10.0.0.9", 5000), None, 1, dependencies.UNKNOWN_CLIENT_KEY),
        # Two trusted hops: step one address further left than that.
        (("10.0.0.9", 5000), "spoofed.example, 203.0.113.9, 10.0.0.8", 2, "203.0.113.9"),
        # More trusted hops than the header has entries: nothing in the header can be
        # attributed to a trusted hop, so this fails closed onto the one bucket the
        # client cannot rotate rather than onto an address that may have come from a
        # header.
        (("10.0.0.9", 5000), "203.0.113.9", 3, dependencies.UNKNOWN_CLIENT_KEY),
    ],
)
def test_rate_limit_key_function(monkeypatch, peer, forwarded_for, trusted_count, expected):
    """The bucket key is the client the trusted proxy chain observed."""
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", str(trusted_count))
    assert dependencies.get_client_key(_make_request(peer, forwarded_for)) == expected


def test_limiter_is_wired_to_the_client_key_function():
    """The limiter must key on get_client_key, not on the transport peer.

    The unit table above can only show the function is right; this shows the limiter
    actually calls it. Reverting the wiring to slowapi's get_remote_address leaves
    that table green, so the wiring needs a guard of its own.
    """
    assert dependencies.limiter._key_func is dependencies.get_client_key


def test_trusted_proxy_count_fails_fast_in_production(monkeypatch):
    """ENV=production with the hop count undeclared must refuse to boot.

    This is the deploy that would otherwise silently throttle every user as one
    bucket. An explicit "0" is a declaration rather than an omission, so it is
    accepted, and only means "no proxy in front".
    """
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("TRUSTED_PROXY_COUNT", raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        dependencies.configure_proxy_trust()
    assert "TRUSTED_PROXY_COUNT" in str(excinfo.value)

    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "0")
    assert dependencies.configure_proxy_trust() == 0
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    assert dependencies.configure_proxy_trust() == 1

    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("TRUSTED_PROXY_COUNT", raising=False)
    assert dependencies.configure_proxy_trust() == dependencies.DEFAULT_TRUSTED_PROXY_COUNT


def test_trusted_proxy_count_rejects_values_that_are_not_a_hop_count(monkeypatch):
    """A garbage count is a startup error, not a silent fallback to the default."""
    for raw in ("not-a-number", "-2", "1.5", ""):
        monkeypatch.setenv("TRUSTED_PROXY_COUNT", raw)
        with pytest.raises(RuntimeError):
            dependencies.configure_proxy_trust()


def test_app_startup_refuses_to_boot_without_a_declared_proxy_count():
    """The guard is wired into startup, not only into a helper.

    Booting the real app in a subprocess with ENV=production and no
    TRUSTED_PROXY_COUNT must abort, naming the variable.
    """
    env = dict(os.environ, ENV="production", DATABASE_URL="sqlite:///:memory:")
    env.pop("TRUSTED_PROXY_COUNT", None)

    result = subprocess.run(
        [sys.executable, "-c", "import main"],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode != 0, "boot must fail, not start with a shared rate-limit bucket"
    assert "TRUSTED_PROXY_COUNT" in result.stderr
    assert "RuntimeError" in result.stderr


def test_login_rate_limit_buckets_clients_behind_one_proxy(monkeypatch):
    """Two clients behind the same proxy get independent login buckets.

    The requests arrive from one fixed peer address that stands in for the
    platform router, and the per-client identity arrives as X-Forwarded-For -
    which is how it arrives on the platform, and what the old peer-keyed limiter
    threw away.
    """
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "1")
    dependencies.limiter.reset()
    try:
        router = TestClient(app, client=("10.0.0.7", 50000))

        for _ in range(5):
            res = router.post(
                "/api/auth/login",
                data={"username": "nonexistent", "password": "any"},
                headers={"X-Forwarded-For": "203.0.113.9"},
            )
            assert res.status_code == 401

        blocked = router.post(
            "/api/auth/login",
            data={"username": "nonexistent", "password": "any"},
            headers={"X-Forwarded-For": "203.0.113.9"},
        )
        assert blocked.status_code == 429, "the 6th login from the same client must be throttled"

        # A different client arriving through the very same proxy is unaffected.
        other = router.post(
            "/api/auth/login",
            data={"username": "nonexistent", "password": "any"},
            headers={"X-Forwarded-For": "198.51.100.4"},
        )
        assert other.status_code == 401, "exhausting one client's limit must not throttle another"
    finally:
        dependencies.limiter.reset()


def test_login_rate_limit_ignores_spoofed_header_from_untrusted_peer(monkeypatch):
    """With nothing trusted in front, rotating the header opens no new bucket.

    Five attempts from one peer, each claiming a different X-Forwarded-For client,
    must exhaust that peer's single bucket.
    """
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "0")
    dependencies.limiter.reset()
    try:
        router = TestClient(app, client=("10.0.0.7", 50000))

        for index in range(5):
            res = router.post(
                "/api/auth/login",
                data={"username": "nonexistent", "password": "any"},
                headers={"X-Forwarded-For": f"9.9.9.{index}"},
            )
            assert res.status_code == 401

        res = router.post(
            "/api/auth/login",
            data={"username": "nonexistent", "password": "any"},
            headers={"X-Forwarded-For": "9.9.9.99"},
        )
        assert res.status_code == 429, "a spoofed X-Forwarded-For from an untrusted peer must not open a fresh bucket"
    finally:
        dependencies.limiter.reset()


def test_launchers_trust_the_platform_proxy_headers():
    """Both launchers must pin uvicorn's forwarded-header trust to loopback.

    A '*' here is what let a client-supplied header write scope["client"], and
    with it every TRUSTED_PROXY_COUNT that cannot attribute a client from the
    header falls back to a key the caller rotates. Loopback-only keeps
    scope["client"] the real transport peer for a routed request; the app
    resolves the client itself from the header (dependencies.get_client_key).
    """
    with open("Procfile", "r", encoding="utf-8") as f:
        procfile = f.read()
    with open("Dockerfile", "r", encoding="utf-8") as f:
        dockerfile = f.read()

    assert "--proxy-headers" in procfile, "uvicorn must be told to honour X-Forwarded-For"
    for content, name in ((procfile, "Procfile"), (dockerfile, "Dockerfile")):
        assert "--forwarded-allow-ips=" + SHIPPED_FORWARDED_ALLOW_IPS in content, (
            f"{name} must restrict forwarded-header trust to loopback"
        )
        assert "--forwarded-allow-ips=*" not in content, (
            f"{name} must not trust an arbitrary peer with the client's identity"
        )


def test_uvicorn_proxy_headers_middleware_resolves_the_client():
    """The shipped forwarded-header policy keeps scope['client'] the transport peer.

    Drives uvicorn's real ProxyHeadersMiddleware. With the policy the launchers
    ship, a request that came through the router is NOT rewritten from its
    header; only a proxy on the same host (loopback) still is, which is the
    legitimate local case. '*' - the value this task replaced - rewrites from the
    header for any peer, and that is the hole the app no longer leans on.
    """
    router = ("10.0.0.7", 50000)

    shipped = _through_proxy_headers(router, "203.0.113.9", SHIPPED_FORWARDED_ALLOW_IPS)
    assert shipped.client == router, "a routed request must keep the transport peer"
    assert shipped.client.host != "203.0.113.9"

    # The one peer the shipped policy still trusts: a proxy on the same host.
    local = _through_proxy_headers(("127.0.0.1", 50000), "203.0.113.9", SHIPPED_FORWARDED_ALLOW_IPS)
    assert local.client.host == "203.0.113.9", "loopback peers stay trusted"

    # The value this task replaced, asserted only to document what it did.
    blanket = _through_proxy_headers(router, "203.0.113.9", "*")
    assert blanket.client.host == "203.0.113.9", "'*' copies the header's left-most entry"


def test_spoofed_forwarded_for_cannot_rotate_the_bucket_under_the_launcher_policy(monkeypatch):
    """A header the client controls cannot mint a new rate-limit bucket.

    Runs the whole stack for a request that really came through the router: the
    real ProxyHeadersMiddleware configured with whatever the launchers ship, into
    the real get_client_key. Whatever a request cannot attribute from the header,
    it must key the same way every time.

    This fails if the launchers ship a blanket forwarded-allow-ips: uvicorn then
    copies the header's left-most entry into scope["client"], get_client_key
    reads it as the peer, and both fallbacks become a key the caller rotates.
    """
    trusted_hosts = _launcher_forwarded_allow_ips()
    router = ("198.51.100.99", 50000)   # the platform router, never loopback
    spoofed = ("9.9.9.1", "9.9.9.2", "9.9.9.3")

    # trusted=0: no hop to believe. trusted=2 against a header no proxy
    # appending can produce: nothing in the header is attributable either.
    for trusted_count, why in ((0, "no trusted hop"), (2, "more hops than the header can show")):
        monkeypatch.setenv("TRUSTED_PROXY_COUNT", str(trusted_count))
        keys = set()
        for header in spoofed:
            request = _through_proxy_headers(router, header, trusted_hosts)
            keys.add(dependencies.get_client_key(request))
        assert len(keys) == 1, f"{why}: the bucket rotated across spoofed headers ({keys})"
        assert keys.isdisjoint(spoofed), f"{why}: a header value became the bucket key"

    # The same request through the shipped policy is keyed on the router's
    # address - too broad, but not something the caller can steer.
    monkeypatch.setenv("TRUSTED_PROXY_COUNT", "0")
    keys = {
        dependencies.get_client_key(_through_proxy_headers(router, header, trusted_hosts))
        for header in spoofed
    }
    assert keys == {"198.51.100.99"}


# ============================================================================
# Task 3 — response header hygiene
# ============================================================================
# Three defects in main.py, all of them "one policy for everything":
#
#   * Cache-Control: no-store was set on every response, so /docs and the
#     assets the Swagger UI page loads were uncacheable and re-downloaded on
#     every visit.
#   * one Content-Security-Policy served both the API and the docs page. The
#     docs page needs an inline script, so every /api/ response carried
#     'unsafe-inline' in script-src - which is not an XSS defence at all.
#   * notifications.router was included twice (bare and under /api), and
#     because slowapi keys a decorated limit on the request path, the admin
#     broadcast endpoint had two independent 1/minute buckets: two broadcasts a
#     minute instead of one.
#
# The fix splits the header policy: no-store for every response outside the
# docs surface, a strict CSP for every response that is not a docs page, and
# one registration of the router instead of two.
# test_swagger_docs_csp_compatibility already existed above (it predates this
# task); it is updated in place there, kept at its original location, so the
# docs policy is asserted where the docs-surface test has always lived.


def _an_api_response(client):
    """A real /api/ response. Reset first: the login limit is 5/minute."""
    dependencies.limiter.reset()
    return client.post(
        "/api/auth/login", data={"username": "no_such_user_here", "password": "whatever"}
    )


def test_cache_control_covers_the_whole_api_surface():
    """no-store belongs to every API response, not just the /api/ ones.

    Set on every response it made the docs page and the assets it loads
    uncacheable, so the docs surface is now the exception. But the exception
    is the docs surface, not the /api/ prefix: /shipments, /statuses,
    /notifications/* and the rest of the bare endpoints read the session
    exactly like the /api/* ones do, and they carried no-store before it was
    scoped. Scoping to /api/ would silently drop the header from all of them,
    so the assertion is on the whole API surface - both prefixes - with only
    the docs pages and the schema they fetch left cacheable.
    """
    client = TestClient(app)

    api_res = _an_api_response(client)
    assert api_res.status_code == 401
    assert api_res.headers.get("cache-control") == "no-store"

    # The bare JSON endpoints are part of the same session-bearing surface.
    bare = (
        "/health",
        "/statuses",
        "/shipments",
        "/notifications/vapid-key",   # 401 unauthenticated, still no-store
    )
    for path in bare:
        res = client.get(path)
        assert res.status_code in (200, 401), (path, res.status_code)
        assert res.headers.get("cache-control") == "no-store", (
            f"{path} is a session-bearing API response and must carry no-store"
        )

    # The docs surface is what stays cacheable: the HTML pages, the schema
    # they fetch at runtime, and the OAuth2 redirect page Swagger opens.
    for path in ("/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"):
        res = client.get(path)
        assert res.status_code == 200, path
        assert "cache-control" not in res.headers, (
            f"{path} is part of the docs surface and must stay cacheable"
        )


def test_api_csp_has_no_inline_script_and_names_no_origin():
    """The API surface gets a script-src that actually means something.

    One policy was shipped for the whole app because of the docs page, and the
    docs page needs an inline script - so every /api/ response carried a
    script-src that any injected markup satisfies. The API surface never
    renders a document, so it gets a policy with no inline script, no
    third-party origin, and the hardening that survives a later widening of
    script-src.
    """
    client = TestClient(app)

    scoped = (
        ("/api/", _an_api_response(client)),
        ("/health", client.get("/health")),
        ("/openapi.json", client.get("/openapi.json")),
    )
    for label, response in scoped:
        assert response.status_code in (200, 401), label
        csp = response.headers["content-security-policy"]
        directives = _csp_directives(csp)
        assert directives["script-src"] == ["'self'"], label
        assert "'unsafe-inline'" not in csp, label
        for directive, tokens in directives.items():
            for token in tokens:
                assert "://" not in token, (
                    f"{label}: {directive} names {token}, which the API surface does not load"
                )
        assert directives["object-src"] == ["'none'"], label
        assert directives["frame-ancestors"] == ["'none'"], label
        assert directives["default-src"] == ["'self'"], label


def _notifications_router_registrations():
    """Every registration of the notifications router, read off the app.

    FastAPI 0.142 nests an included router in an _IncludedRouter wrapper
    instead of flattening its routes into app.routes, so the count has to be
    read off that wrapper. What the wrapper exposes - one registration object
    per include_router() call - is exactly what the doubled budget hid behind.
    """
    import routers.notifications as notifications_router

    return [
        route for route in app.routes
        if type(route).__name__ == "_IncludedRouter"
        and getattr(route, "original_router", None) is notifications_router.router
    ]


def test_the_notifications_router_is_registered_exactly_once():
    """One registration: a second would be a second path, and a second bucket.

    slowapi keys a decorated limit on the request path, so including the router
    twice (bare and under /api) gives the 1/minute broadcast endpoint two
    independent budgets. Serving both prefixes with a redirect alias was tried
    and is gone: it broke clients that send the session cookie per request,
    and nothing in the frontend calls the /api prefix.
    """
    registrations = _notifications_router_registrations()
    assert len(registrations) == 1, (
        "notifications.router must be included once: a second registration is a second "
        "1/minute bucket on the broadcast endpoint, not extra capacity"
    )
    assert not registrations[0].include_context.prefix, (
        "the single registration must live on the bare prefix the frontend calls"
    )


def test_the_notification_path_set_is_the_intended_one():
    """Exactly one prefix serves notifications: the bare one.

    The schema is the exact set of endpoints the router really defines, and a
    second include_router() would have left an /api/notifications/* duplicate
    of all four behind. The /api prefix must not be served at all - a second
    path would be a second rate-limit bucket, and a redirect alias would break
    cookie-per-request clients, so 404 is the correct answer for it.
    """
    paths = sorted(path for path in app.openapi()["paths"] if "notifications" in path)
    assert paths == [
        "/notifications/send",
        "/notifications/subscribe",
        "/notifications/unsubscribe",
        "/notifications/vapid-key",
    ]

    client = TestClient(app)
    dependencies.limiter.reset()
    # Probe the real server, not the cached schema: any echo of the dead
    # prefix (a redirect alias, a second registration) answers 3xx/401/405
    # here instead of 404.
    assert client.get("/api/notifications/vapid-key").status_code == 404, (
        "/api/notifications/vapid-key must not be served"
    )
    assert client.post("/api/notifications/send", json={"title": "t", "body": "b"}).status_code == 404, (
        "/api/notifications/send must not be served"
    )


def test_the_broadcast_rate_limit_is_enforced_on_the_single_notification_path():
    """1/minute on /notifications/send, and no second path to spend it twice.

    The limit has to actually bite on the one path that serves broadcasts -
    without the decorator the second call would succeed - and there must be no
    other notification path, because slowapi keys a bucket on the request
    path: a second prefix would be a second budget, and the limit this
    asserts would silently become two.
    """
    app.dependency_overrides[dependencies.get_current_user] = lambda: {
        "id": 1, "username": "admin_user", "role": "admin", "is_admin": True
    }
    # The 200 below queues a background fan-out; the test suite shares one
    # in-memory database with the app (test_security_fixes.py patches
    # database.SessionLocal), so rows another test added would be pushed for
    # real. Empty the table so the assertion is about the limit, not delivery.
    from database import PushSubscription
    clear_db = TestSessionLocal()
    clear_db.query(PushSubscription).delete()
    clear_db.commit()
    clear_db.close()
    dependencies.limiter.reset()
    try:
        client = TestClient(app)

        first = client.post("/notifications/send", json={"title": "First", "body": "b"})
        assert first.status_code == 200

        # The second broadcast in the same minute is throttled: the limit is
        # enforced on the path the frontend calls.
        second = client.post("/notifications/send", json={"title": "Second", "body": "b"})
        assert second.status_code == 429, (
            "a second broadcast on /notifications/send must be throttled"
        )

        # And the /api prefix does not exist to spend a second budget on.
        dependencies.limiter.reset()
        aliased = client.post("/api/notifications/send", json={"title": "Third", "body": "b"})
        assert aliased.status_code == 404, (
            "/api/notifications must not be served: a second path would double the budget"
        )
    finally:
        app.dependency_overrides.clear()
        dependencies.limiter.reset()
