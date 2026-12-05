"""Per-tenant metrics for GET /admin/metrics, read from the views in docs/database/metrics.sql.

OWNER: Son (Monitoring + Ops).

Metadata only: request counts, error rate, latency and PII counts. Never any
prompt or reply text, because audit_log does not hold any.
"""

import logging
from decimal import Decimal
from typing import Any

from fastapi import HTTPException, status

from app.config import settings
from app.services.auth import _connect_db

logger = logging.getLogger(__name__)

# One query per view. The view names are fixed strings here, never user input.
_VIEWS = {
    "requests": "SELECT tenant, requests, pending FROM metrics_requests",
    "error_rate": "SELECT tenant, errors, finished, error_pct FROM metrics_error_rate",
    "latency": "SELECT tenant, avg_ms, p95_ms FROM metrics_latency",
    "pii": "SELECT tenant, entity, caught FROM metrics_pii_caught",
}


def _number(value: Any) -> Any:
    """Postgres numeric comes back as Decimal, which JSON cannot encode."""
    return float(value) if isinstance(value, Decimal) else value


def get_metrics(tenant_name: str | None = None) -> dict[str, Any]:
    """Return metrics for one tenant, or for every tenant when tenant_name is None.

    Raises 503 if the database is not configured or cannot be reached.
    """
    if not settings.database_url:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Metrics unavailable")

    where, params = ("", ()) if tenant_name is None else (" WHERE tenant = %s", (tenant_name,))
    tenants: dict[str, dict[str, Any]] = {}

    def row_for(name: str) -> dict[str, Any]:
        return tenants.setdefault(
            name,
            {
                "tenant": name,
                "requests": 0,
                "pending": 0,
                "errors": 0,
                "finished": 0,
                "error_pct": None,
                "avg_latency_ms": None,
                "p95_latency_ms": None,
                "pii_caught": {},
            },
        )

    try:
        conn = _connect_db(settings.database_url)
    except Exception as exc:
        logger.error("metrics db connect failed error=%s", type(exc).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Metrics unavailable") from exc

    try:
        with conn.cursor() as cur:
            cur.execute(_VIEWS["requests"] + where, params)
            for name, requests, pending in cur.fetchall():
                row_for(name).update(requests=requests, pending=pending)

            cur.execute(_VIEWS["error_rate"] + where, params)
            for name, errors, finished, error_pct in cur.fetchall():
                row_for(name).update(
                    errors=errors, finished=finished, error_pct=_number(error_pct)
                )

            cur.execute(_VIEWS["latency"] + where, params)
            for name, avg_ms, p95_ms in cur.fetchall():
                row_for(name).update(
                    avg_latency_ms=_number(avg_ms), p95_latency_ms=_number(p95_ms)
                )

            cur.execute(_VIEWS["pii"] + where, params)
            for name, entity, caught in cur.fetchall():
                row_for(name)["pii_caught"][entity] = int(caught)
    except Exception as exc:
        logger.error("metrics query failed error=%s", type(exc).__name__)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Metrics unavailable") from exc
    finally:
        conn.close()

    return {
        "scope": "all_tenants" if tenant_name is None else "tenant",
        "tenants": sorted(tenants.values(), key=lambda t: t["requests"], reverse=True),
    }
