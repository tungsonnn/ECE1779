"""Unit tests for API key lifecycle management in app.services.keygen."""

from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
import pytest

from app.services import auth, keygen


class _FakeCursor:
    """Scripted DB cursor that replays responses per execute() call."""

    def __init__(
        self,
        *,
        fetchone_results: list[Any] | None = None,
        fetchall_results: list[list[Any]] | None = None,
        rowcounts: list[int] | None = None,
        fail_on_call: int | None = None,
        error: Exception | None = None,
    ) -> None:
        self._fetchone_results = list(fetchone_results or [])
        self._fetchall_results = list(fetchall_results or [])
        self._rowcounts = list(rowcounts or [])
        self._fail_on_call = fail_on_call
        self._error = error or RuntimeError("db error")
        self.executed: list[tuple[str, tuple]] = []
        self.rowcount: int = 0

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute(self, sql: str, params: tuple) -> None:
        self.executed.append((sql, params))
        call_index = len(self.executed)
        if self._fail_on_call == call_index:
            raise self._error
        if self._rowcounts:
            self.rowcount = self._rowcounts.pop(0)

    def fetchone(self):
        if not self._fetchone_results:
            return None
        return self._fetchone_results.pop(0)

    def fetchall(self):
        if not self._fetchall_results:
            return []
        return self._fetchall_results.pop(0)


class _FakeConnection:
    def __init__(self, cursor: _FakeCursor) -> None:
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return self._cursor

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


# --- Key generation ----------------------------------------------------------


def test_generate_key_returns_high_entropy_plaintext_and_sha256_hash():
    plaintext_1, hash_1 = keygen.generate_key()
    plaintext_2, hash_2 = keygen.generate_key()

    assert plaintext_1 != plaintext_2
    assert hash_1 != hash_2
    assert len(plaintext_1) >= 43  # 32 random bytes base64url-encoded
    assert hash_1 == auth.hash_key_sha256(plaintext_1)
    assert len(hash_1) == 64
    assert plaintext_1 not in hash_1


# --- create_tenant_key -------------------------------------------------------


def test_create_tenant_key_stores_only_hash_and_returns_plaintext(monkeypatch):
    created_at = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    cursor = _FakeCursor(fetchone_results=[(1,), (101, created_at)])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    result = keygen.create_tenant_key(tenant_id=7)

    assert result.id == 101
    assert result.tenant_id == 7
    assert result.created_at == created_at
    assert len(result.api_key) >= 43
    assert conn.committed is True
    assert conn.rolled_back is False
    assert conn.closed is True

    assert len(cursor.executed) == 2
    assert cursor.executed[0] == (keygen._TENANT_EXISTS_QUERY, (7,))
    insert_sql, insert_params = cursor.executed[1]
    assert insert_sql == keygen._KEY_INSERT_QUERY
    assert "tenant_id" in insert_sql
    assert insert_params == (7, auth.hash_key_sha256(result.api_key))
    assert result.api_key not in insert_params


def test_create_tenant_key_allows_multiple_keys_per_tenant(monkeypatch):
    ts1 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    ts2 = datetime(2026, 11, 24, 15, 5, tzinfo=timezone.utc)
    conns = [
        _FakeConnection(_FakeCursor(fetchone_results=[(1,), (10, ts1)])),
        _FakeConnection(_FakeCursor(fetchone_results=[(1,), (11, ts2)])),
    ]
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conns.pop(0))

    first = keygen.create_tenant_key(tenant_id=3)
    second = keygen.create_tenant_key(tenant_id=3)

    assert first.id == 10
    assert second.id == 11
    assert first.tenant_id == second.tenant_id == 3
    assert first.api_key != second.api_key


def test_create_tenant_key_unknown_tenant_raises_404(monkeypatch):
    cursor = _FakeCursor(fetchone_results=[None])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.create_tenant_key(tenant_id=999)

    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert exc.value.detail == "Tenant not found"
    assert len(cursor.executed) == 1
    assert conn.committed is False
    assert conn.rolled_back is True
    assert conn.closed is True


def test_create_tenant_key_rolls_back_and_raises_503_on_insert_error(monkeypatch):
    cursor = _FakeCursor(
        fetchone_results=[(1,)],
        fail_on_call=2,
        error=RuntimeError("unique violation"),
    )
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.create_tenant_key(tenant_id=1)

    assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc.value.detail == "API key service unavailable"
    assert conn.committed is False
    assert conn.rolled_back is True
    assert conn.closed is True


# --- list_tenant_keys --------------------------------------------------------


def test_list_tenant_keys_returns_metadata_without_secrets(monkeypatch):
    ts1 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)
    ts2 = datetime(2026, 11, 24, 15, 10, tzinfo=timezone.utc)
    cursor = _FakeCursor(
        fetchone_results=[(1,)],
        fetchall_results=[[(12, 5, ts2), (11, 5, ts1)]],
    )
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    keys = keygen.list_tenant_keys(tenant_id=5)

    assert keys == [
        keygen.ApiKeyMetadata(id=12, tenant_id=5, created_at=ts2),
        keygen.ApiKeyMetadata(id=11, tenant_id=5, created_at=ts1),
    ]
    assert cursor.executed == [
        (keygen._TENANT_EXISTS_QUERY, (5,)),
        (keygen._KEY_LIST_QUERY, (5,)),
    ]
    assert conn.closed is True


def test_list_tenant_keys_unknown_tenant_raises_404(monkeypatch):
    cursor = _FakeCursor(fetchone_results=[None])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.list_tenant_keys(tenant_id=404)

    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert exc.value.detail == "Tenant not found"
    assert conn.closed is True


# --- revoke_key --------------------------------------------------------------


def test_revoke_key_deletes_matching_tenant_key(monkeypatch):
    cursor = _FakeCursor(rowcounts=[1])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    assert keygen.revoke_key(tenant_id=2, key_id=9) is None
    assert cursor.executed == [(keygen._KEY_DELETE_QUERY, (9, 2))]
    assert conn.committed is True
    assert conn.rolled_back is False
    assert conn.closed is True


def test_revoke_key_missing_or_wrong_tenant_raises_404(monkeypatch):
    cursor = _FakeCursor(rowcounts=[0])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.revoke_key(tenant_id=2, key_id=99)

    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert exc.value.detail == "API key not found"
    assert conn.committed is False
    assert conn.rolled_back is True
    assert conn.closed is True


# --- rotate_tenant_key -------------------------------------------------------


def test_rotate_tenant_key_is_atomic_and_returns_new_plaintext_key(monkeypatch):
    created_at = datetime(2026, 11, 24, 16, 0, tzinfo=timezone.utc)
    cursor = _FakeCursor(
        rowcounts=[1],
        fetchone_results=[(55, created_at)],
    )
    conn = _FakeConnection(cursor)
    connect_calls = 0

    def fake_connect(url: str):
        nonlocal connect_calls
        connect_calls += 1
        return conn

    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", fake_connect)

    rotated = keygen.rotate_tenant_key(tenant_id=4, key_id=12)

    # Single DB connection + single commit guarantees atomic delete + insert.
    assert connect_calls == 1
    assert rotated.id == 55
    assert rotated.tenant_id == 4
    assert rotated.created_at == created_at
    assert len(rotated.api_key) >= 43
    assert conn.committed is True
    assert conn.rolled_back is False
    assert conn.closed is True

    assert cursor.executed == [
        (keygen._KEY_DELETE_QUERY, (12, 4)),
        (keygen._KEY_INSERT_QUERY, (4, auth.hash_key_sha256(rotated.api_key))),
    ]


def test_rotate_tenant_key_missing_key_raises_404_without_inserting(monkeypatch):
    cursor = _FakeCursor(rowcounts=[0])
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.rotate_tenant_key(tenant_id=4, key_id=12)

    assert exc.value.status_code == status.HTTP_404_NOT_FOUND
    assert exc.value.detail == "API key not found"
    assert len(cursor.executed) == 1
    assert conn.committed is False
    assert conn.rolled_back is True
    assert conn.closed is True


def test_rotate_tenant_key_rolls_back_delete_if_insert_fails(monkeypatch):
    cursor = _FakeCursor(
        rowcounts=[1],
        fail_on_call=2,
        error=RuntimeError("disk full"),
    )
    conn = _FakeConnection(cursor)
    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: conn)

    with pytest.raises(HTTPException) as exc:
        keygen.rotate_tenant_key(tenant_id=4, key_id=12)

    assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc.value.detail == "API key service unavailable"
    assert conn.committed is False
    assert conn.rolled_back is True
    assert conn.closed is True


# --- Missing / broken DB configuration ---------------------------------------


@pytest.mark.parametrize(
    "call",
    [
        lambda: keygen.create_tenant_key(1),
        lambda: keygen.list_tenant_keys(1),
        lambda: keygen.revoke_key(1, 10),
        lambda: keygen.rotate_tenant_key(1, 10),
    ],
)
def test_missing_database_url_fails_closed_with_503(monkeypatch, call):
    monkeypatch.setattr(keygen.settings, "database_url", "")

    with pytest.raises(HTTPException) as exc:
        call()

    assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc.value.detail == "API key service unavailable"


def test_db_connect_failure_fails_closed_with_503(monkeypatch):
    def broken_connect(url: str):
        raise ConnectionError("postgres unreachable")

    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", broken_connect)

    with pytest.raises(HTTPException) as exc:
        keygen.create_tenant_key(1)

    assert exc.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert exc.value.detail == "API key service unavailable"


# --- Interoperability with auth.authenticate ---------------------------------


def test_created_key_authenticates_against_stored_hash(monkeypatch):
    created_at = datetime(2026, 11, 24, 17, 0, tzinfo=timezone.utc)
    create_cursor = _FakeCursor(fetchone_results=[(1,), (20, created_at)])
    create_conn = _FakeConnection(create_cursor)

    monkeypatch.setattr(keygen.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(keygen, "_connect_db", lambda url: create_conn)

    created = keygen.create_tenant_key(tenant_id=7)
    stored_hash = create_cursor.executed[1][1][1]

    # Simulate auth.authenticate looking up the hash persisted by keygen.
    class _LookupCursor:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def execute(self, sql: str, params: tuple) -> None:
            self._match = params == (stored_hash,)

        def fetchone(self):
            return (7, "Security Team") if self._match else None

    class _LookupConn:
        def cursor(self):
            return _LookupCursor()

        def close(self):
            pass

    monkeypatch.setattr(auth.settings, "database_url", "postgresql://fake/db")
    monkeypatch.setattr(auth, "_connect_db", lambda url: _LookupConn())

    tenant = auth.authenticate(created.api_key)
    assert tenant.id == 7
    assert tenant.name == "Security Team"
