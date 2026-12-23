import os
import re
import tempfile
from pathlib import Path

# Configure the app *before* importing it. Defaults to a throwaway SQLite file; set
# TEST_DATABASE_URL to run against PostgreSQL (all tables are dropped and recreated per test).
_TMP = Path(tempfile.mkdtemp(prefix="nexus-test-"))
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{(_TMP / 'test.db').as_posix()}"
os.environ["SECRET_KEY"] = "test-secret-key-that-is-long-enough-1234567890"
os.environ["GROQ_API_KEY"] = ""
os.environ["ENVIRONMENT"] = "test"
os.environ["NEXUS_ENV_FILE"] = ""  # ignore any local .env: tests run on defaults only

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import auth as auth_module  # noqa: E402
from app.auth import login_throttle  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from seed import seed_demo  # noqa: E402

auth_module.BCRYPT_ROUNDS = 4  # fast hashing for tests

CSRF_RE = re.compile(r'<meta name="csrf-token" content="([^"]+)">')


@pytest.fixture(autouse=True)
def fresh_db():
    Base.metadata.drop_all(engine)
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        seed_demo(db)
    login_throttle.clear()
    yield


@pytest.fixture
def db():
    with SessionLocal() as session:
        yield session


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def csrf_from(html: str) -> str:
    match = CSRF_RE.search(html)
    assert match, "csrf meta tag missing"
    return match.group(1)


def login(client: TestClient, email: str, password: str) -> TestClient:
    token = csrf_from(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"email": email, "password": password, "csrf_token": token, "next": "/dashboard"},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    client.headers["X-CSRF-Token"] = csrf_from(client.get("/dashboard").text)
    return client


@pytest.fixture
def as_admin(client):
    return login(client, "admin@example.com", "admin123")


@pytest.fixture
def as_manager(client):
    return login(client, "manager@example.com", "manager123")


@pytest.fixture
def as_user1(client):
    return login(client, "user1@example.com", "user123")


@pytest.fixture
def as_user4(client):
    return login(client, "user4@example.com", "user123")
