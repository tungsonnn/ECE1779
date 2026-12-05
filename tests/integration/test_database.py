"""Integration tests against a real PostgreSQL.

The unit tests fake every service. These run the real SQL: the schema and
metrics views from docs/database/, the audit writes, the API-key lookup and
the rate limit.

Skipped unless TEST_DATABASE_URL points at a disposable database, because each
test drops and recreates the whole schema:

    TEST_DATABASE_URL=postgresql://proxy:pass@localhost:5432/proxy_test pytest -m integration
"""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from fastapi import HTTPException

from app.config import settings
from app.schemas import Tenant
from app.services import audit, auth, health, keygen, metrics

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
SQL_DIR = Path(__file__).resolve().parents[2] / "docs" / "database"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL not set"),
]


@pytest.fixture
def db(monkeypatch):
    """A fresh database built from the same SQL files Compose and Kubernetes use."""
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        for name in ("schema.sql", "metrics.sql", "seed-dev.sql"):
            conn.execute((SQL_DIR / name).read_text())
    monkeypatch.setattr(settings, "database_url", TEST_DATABASE_URL)
    with psycopg.connect(TEST_DATABASE_URL, autocommit=True) as conn:
        yield conn


def _audit_row(conn, request_id):
    return conn.execute(
        "SELECT tenant_id, status, latency_ms, entity_counts, error_code "
        "FROM audit_log WHERE request_id = %s",
        (request_id,),
    ).fetchone()


# ------------------------------------------------------------ schema


def test_audit_log_has_no_column_for_content(db):
    """The "never stores content" claim, checked against the real table."""
    columns = {
        row[0]
        for row in db.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'audit_log'"
        )
    }
    assert columns == {
        "id", "request_id", "tenant_id", "created_at",
        "status", "entity_counts", "latency_ms", "error_code",
    }


def test_status_outside_allowed_values_is_rejected(db):
    with pytest.raises(psycopg.errors.CheckViolation):
        db.execute(
            "INSERT INTO audit_log (request_id, tenant_id, status) VALUES (%s, 1, 'done')",
            (str(uuid.uuid4()),),
        )


# ------------------------------------------------------------ two-phase audit


def test_pending_row_then_completed_row(db):
    request_id = str(uuid.uuid4())

    audit.insert_pending(request_id, 1)
    assert _audit_row(db, request_id) == (1, "pending", None, {}, None)

    audit.complete_row(request_id, "ok", 120, {"PERSON": 2, "EMAIL_ADDRESS": 1})
    assert _audit_row(db, request_id) == (
        1, "ok", 120, {"PERSON": 2, "EMAIL_ADDRESS": 1}, None,
    )


def test_completing_an_unknown_request_raises(db):
    with pytest.raises(audit.AuditUnavailable):
        audit.complete_row(str(uuid.uuid4()), "ok", 10, {})


def test_audit_write_fails_closed_when_database_is_unreachable(db, monkeypatch):
    monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")
    with pytest.raises(audit.AuditUnavailable):
        audit.insert_pending(str(uuid.uuid4()), 1)


# ------------------------------------------------------------ metrics views


def test_metrics_views_summarize_the_audit_log(db):
    rows = [
        ("ok", 100, '{"PERSON": 2}'),
        ("ok", 300, '{"PERSON": 1, "EMAIL_ADDRESS": 1}'),
        ("error", 200, "{}"),
        ("pending", None, "{}"),
    ]
    for status, latency, counts in rows:
        db.execute(
            "INSERT INTO audit_log (request_id, tenant_id, status, latency_ms, entity_counts) "
            "VALUES (%s, 1, %s, %s, %s)",
            (str(uuid.uuid4()), status, latency, counts),
        )

    assert db.execute(
        "SELECT requests, pending FROM metrics_requests WHERE tenant = 'Demo Team A'"
    ).fetchone() == (4, 1)

    errors, finished, error_pct = db.execute(
        "SELECT errors, finished, error_pct FROM metrics_error_rate WHERE tenant = 'Demo Team A'"
    ).fetchone()
    assert (errors, finished, float(error_pct)) == (1, 3, 33.3)  # pending rows excluded

    avg_ms, p95_ms = db.execute(
        "SELECT avg_ms, p95_ms FROM metrics_latency WHERE tenant = 'Demo Team A'"
    ).fetchone()
    assert (float(avg_ms), float(p95_ms)) == (200.0, 290.0)

    caught = dict(
        db.execute(
            "SELECT entity, caught FROM metrics_pii_caught WHERE tenant = 'Demo Team A'"
        ).fetchall()
    )
    assert caught == {"PERSON": 3, "EMAIL_ADDRESS": 1}


# ------------------------------------------------------------ API keys and rate limit


def test_issued_key_authenticates_and_only_its_hash_is_stored(db):
    created = keygen.create_tenant_key(1)

    assert auth.authenticate(created.api_key) == Tenant(id=1, name="Demo Team A")
    stored = db.execute("SELECT key_hash FROM api_keys").fetchall()
    assert stored == [(auth.hash_key_sha256(created.api_key),)]
    assert created.api_key not in str(stored)


def test_unknown_key_is_401(db):
    keygen.create_tenant_key(1)
    with pytest.raises(HTTPException) as exc:
        auth.authenticate("not-a-real-key")
    assert exc.value.status_code == 401


def test_rate_limit_counts_the_tenants_recent_requests(db, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    tenant = Tenant(id=1, name="Demo Team A")

    auth.check_rate_limit(tenant)  # 0 recent requests: allowed
    for _ in range(2):
        audit.insert_pending(str(uuid.uuid4()), 1)

    with pytest.raises(HTTPException) as exc:
        auth.check_rate_limit(tenant)
    assert exc.value.status_code == 429
    auth.check_rate_limit(Tenant(id=2, name="Demo Team B"))  # other tenant unaffected


# ------------------------------------------------------------ health


def test_deep_health_database_check(db, monkeypatch):
    assert health.check_database() == "ok"
    monkeypatch.setattr(settings, "database_url", "postgresql://nobody@127.0.0.1:1/none")
    assert health.check_database() == "down"


# ------------------------------------------------------------ /admin/metrics data


def test_metrics_are_scoped_to_one_tenant(db):
    for tenant_id, status, latency, counts in [
        (1, "ok", 100, '{"PERSON": 2}'),
        (1, "error", 300, "{}"),
        (2, "ok", 50, '{"EMAIL_ADDRESS": 1}'),
    ]:
        db.execute(
            "INSERT INTO audit_log (request_id, tenant_id, status, latency_ms, entity_counts) "
            "VALUES (%s, %s, %s, %s, %s)",
            (str(uuid.uuid4()), tenant_id, status, latency, counts),
        )

    mine = metrics.get_metrics("Demo Team A")
    assert mine["scope"] == "tenant"
    assert [t["tenant"] for t in mine["tenants"]] == ["Demo Team A"]
    team_a = mine["tenants"][0]
    assert (team_a["requests"], team_a["errors"], team_a["error_pct"]) == (2, 1, 50.0)
    assert team_a["pii_caught"] == {"PERSON": 2}

    everyone = metrics.get_metrics()
    assert {t["tenant"] for t in everyone["tenants"]} == {"Demo Team A", "Demo Team B"}
