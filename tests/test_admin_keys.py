"""HTTP and auth tests for the /admin tenant API key management endpoints.

No Postgres needed: keygen service calls are monkeypatched, while FastAPI
routing, dependency injection (require_admin_key), status codes, headers,
and Pydantic serialization run end-to-end via TestClient.
"""

from datetime import datetime, timezone

from fastapi import HTTPException, status
from fastapi.testclient import TestClient
import pytest

from app import main
from app.services import auth, keygen

client = TestClient(main.app)

ADMIN_KEY = "test-super-secret-admin-key"
ADMIN_HEADERS = {"X-Admin-Key": ADMIN_KEY}
SAMPLE_TS = datetime(2026, 12, 4, 14, 0, 0, tzinfo=timezone.utc)

ALL_ADMIN_ROUTES = [
    ("POST", "/admin/tenants/1/keys"),
    ("GET", "/admin/tenants/1/keys"),
    ("DELETE", "/admin/tenants/1/keys/10"),
    ("POST", "/admin/tenants/1/keys/10/rotate"),
]


@pytest.fixture
def configured_admin_key(monkeypatch):
    monkeypatch.setattr(auth.settings, "admin_key", ADMIN_KEY)
    return ADMIN_KEY


# ------------------------------------------------------------ admin auth


@pytest.mark.parametrize("method,path", ALL_ADMIN_ROUTES)
def test_admin_endpoints_fail_closed_503_when_admin_key_unset(
    monkeypatch, method, path
):
    called = False

    def should_not_run(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("keygen should not be called when ADMIN_KEY is unset")

    monkeypatch.setattr(auth.settings, "admin_key", "")
    monkeypatch.setattr(keygen, "create_tenant_key", should_not_run)
    monkeypatch.setattr(keygen, "list_tenant_keys", should_not_run)
    monkeypatch.setattr(keygen, "revoke_key", should_not_run)
    monkeypatch.setattr(keygen, "rotate_tenant_key", should_not_run)

    r = client.request(method, path, headers={"X-Admin-Key": "anything"})
    assert r.status_code == 503
    assert r.json()["detail"] == "Admin service unavailable"
    assert called is False


@pytest.mark.parametrize("method,path", ALL_ADMIN_ROUTES)
def test_admin_endpoints_reject_missing_header_401(
    configured_admin_key, monkeypatch, method, path
):
    monkeypatch.setattr(
        keygen, "create_tenant_key", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "list_tenant_keys", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "revoke_key", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "rotate_tenant_key", lambda *a, **k: pytest.fail("should not run")
    )

    r = client.request(method, path)
    assert r.status_code == 401
    assert r.headers.get("www-authenticate") == "ApiKey"


@pytest.mark.parametrize("method,path", ALL_ADMIN_ROUTES)
def test_admin_endpoints_reject_wrong_key_401(
    configured_admin_key, monkeypatch, method, path
):
    monkeypatch.setattr(
        keygen, "create_tenant_key", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "list_tenant_keys", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "revoke_key", lambda *a, **k: pytest.fail("should not run")
    )
    monkeypatch.setattr(
        keygen, "rotate_tenant_key", lambda *a, **k: pytest.fail("should not run")
    )

    r = client.request(method, path, headers={"X-Admin-Key": "wrong-key"})
    assert r.status_code == 401
    assert r.json()["detail"] == "Invalid admin key"


def test_tenant_api_key_header_cannot_access_admin_endpoints(configured_admin_key):
    r = client.get("/admin/tenants/1/keys", headers={"X-API-Key": ADMIN_KEY})
    assert r.status_code == 401


# ------------------------------------------------------------ create


def test_create_tenant_key_returns_201_and_no_store(configured_admin_key, monkeypatch):
    seen = []

    def fake_create(tenant_id: int) -> keygen.CreatedApiKey:
        seen.append(tenant_id)
        return keygen.CreatedApiKey(
            id=42,
            tenant_id=tenant_id,
            api_key="plaintext-once-key",
            created_at=SAMPLE_TS,
        )

    monkeypatch.setattr(keygen, "create_tenant_key", fake_create)

    r = client.post("/admin/tenants/7/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 201
    assert r.headers.get("cache-control") == "no-store"
    assert seen == [7]
    assert r.json() == {
        "id": 42,
        "tenant_id": 7,
        "api_key": "plaintext-once-key",
        "created_at": "2026-12-04T14:00:00Z",
    }


def test_create_tenant_key_404_when_tenant_missing(configured_admin_key, monkeypatch):
    def fake_create(tenant_id: int):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")

    monkeypatch.setattr(keygen, "create_tenant_key", fake_create)

    r = client.post("/admin/tenants/999/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 404
    assert r.json()["detail"] == "Tenant not found"


# ------------------------------------------------------------ list


def test_list_tenant_keys_returns_metadata_without_secrets(
    configured_admin_key, monkeypatch
):
    def fake_list(tenant_id: int) -> list[keygen.ApiKeyMetadata]:
        return [
            keygen.ApiKeyMetadata(id=12, tenant_id=tenant_id, created_at=SAMPLE_TS),
            keygen.ApiKeyMetadata(id=11, tenant_id=tenant_id, created_at=SAMPLE_TS),
        ]

    monkeypatch.setattr(keygen, "list_tenant_keys", fake_list)

    r = client.get("/admin/tenants/3/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    body = r.json()
    assert body == [
        {"id": 12, "tenant_id": 3, "created_at": "2026-12-04T14:00:00Z"},
        {"id": 11, "tenant_id": 3, "created_at": "2026-12-04T14:00:00Z"},
    ]
    for item in body:
        assert "api_key" not in item
        assert "key_hash" not in item


def test_list_tenant_keys_404_when_tenant_missing(configured_admin_key, monkeypatch):
    def fake_list(tenant_id: int):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")

    monkeypatch.setattr(keygen, "list_tenant_keys", fake_list)

    r = client.get("/admin/tenants/999/keys", headers=ADMIN_HEADERS)
    assert r.status_code == 404


# ------------------------------------------------------------ revoke


def test_revoke_tenant_key_returns_204(configured_admin_key, monkeypatch):
    seen = []

    def fake_revoke(tenant_id: int, key_id: int) -> None:
        seen.append((tenant_id, key_id))

    monkeypatch.setattr(keygen, "revoke_key", fake_revoke)

    r = client.delete("/admin/tenants/2/keys/15", headers=ADMIN_HEADERS)
    assert r.status_code == 204
    assert r.content == b""
    assert seen == [(2, 15)]


def test_revoke_tenant_key_404_when_key_missing(configured_admin_key, monkeypatch):
    def fake_revoke(tenant_id: int, key_id: int) -> None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")

    monkeypatch.setattr(keygen, "revoke_key", fake_revoke)

    r = client.delete("/admin/tenants/2/keys/999", headers=ADMIN_HEADERS)
    assert r.status_code == 404
    assert r.json()["detail"] == "API key not found"


# ------------------------------------------------------------ rotate


def test_rotate_tenant_key_returns_200_and_no_store(configured_admin_key, monkeypatch):
    seen = []

    def fake_rotate(tenant_id: int, key_id: int) -> keygen.CreatedApiKey:
        seen.append((tenant_id, key_id))
        return keygen.CreatedApiKey(
            id=55,
            tenant_id=tenant_id,
            api_key="rotated-plaintext-key",
            created_at=SAMPLE_TS,
        )

    monkeypatch.setattr(keygen, "rotate_tenant_key", fake_rotate)

    r = client.post("/admin/tenants/4/keys/19/rotate", headers=ADMIN_HEADERS)
    assert r.status_code == 200
    assert r.headers.get("cache-control") == "no-store"
    assert seen == [(4, 19)]
    assert r.json() == {
        "id": 55,
        "tenant_id": 4,
        "api_key": "rotated-plaintext-key",
        "created_at": "2026-12-04T14:00:00Z",
    }


def test_rotate_tenant_key_404_when_key_missing(configured_admin_key, monkeypatch):
    def fake_rotate(tenant_id: int, key_id: int):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "API key not found")

    monkeypatch.setattr(keygen, "rotate_tenant_key", fake_rotate)

    r = client.post("/admin/tenants/4/keys/999/rotate", headers=ADMIN_HEADERS)
    assert r.status_code == 404
    assert r.json()["detail"] == "API key not found"
