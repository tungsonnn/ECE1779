"""FastAPI application and HTTP routes.

OWNER: Ammar (App + Deploy).

Deliberately thin: it translates HTTP into a pipeline call and back.
"""

import logging

from fastapi import APIRouter, Depends, FastAPI, Header, Response, status

from app import pipeline
from app.config import settings
from app.schemas import (
    ApiKeyMetadataResponse,
    ChatRequest,
    ChatResponse,
    CreatedApiKeyResponse,
    HealthResponse,
)
from app.services import auth, keygen, metrics
from app.services import health as health_checks  # aliased: main.py also defines a health() route

# Configure logging - stdout is the log destination under Docker and Kubernetes - never write to files.
logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)
logger.info("starting app_env=%s log_level=%s", settings.app_env, settings.log_level)

app = FastAPI(title="LLM PII Proxy")


# Check values that mean a dependency is broken. Anything else ("ok", "not_configured", "echo_mode") does not fail the health check.
_FAILING = {"down", "error"}


@app.post("/v1/chat", response_model=ChatResponse)
def chat(
    request: ChatRequest,
    x_api_key: str | None = Header(default=None, alias="X-API-Key"), 
) -> ChatResponse:
    """Sanitize a prompt, send it to the LLM, and return the restored reply."""
    # No validation, logging, or error handling. ChatRequest validated the
    # body, and the pipeline raises HTTPException which FastAPI renders. default=None on the header lets a missing key reach auth as None and come back as 401.
    return pipeline.run(prompt=request.prompt, api_key=x_api_key)


@app.get("/health", response_model=HealthResponse)
def health() -> HealthResponse:
    """Liveness probe: always 200 if the process can answer at all.

    Deliberately checks no dependencies. Kubernetes restarts a pod whose
    liveness probe fails, and restarting a healthy proxy pod does not fix a
    database or Analyzer outage - it only causes a restart storm. Dependency
    state lives in /health/deep.
    """
    return HealthResponse(status="ok", checks={})


@app.get("/health/deep", response_model=HealthResponse)
def health_deep(response: Response) -> HealthResponse:
    """Readiness probe and uptime check: 503 if a dependency is down.

    Contract agreed with Son. Cheap and unauthenticated: it is polled every
    few seconds.
    """
    checks = {
        "database": health_checks.check_database(),
        "pii_analyzer": health_checks.check_pii_analyzer(),
        # Deliberately NOT pinged: external and paid, and a vendor outage
        # shouldn't pull our pods from rotation (the pipeline returns 502).
        "llm": "ok" if settings.llm_url else "echo_mode",
    }

    if any(v in _FAILING for v in checks.values()):
        # Kubernetes and uptime checks read the status code, not the body.
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="degraded", checks=checks)

    return HealthResponse(status="ok", checks=checks)

@app.get("/admin/metrics")
def admin_metrics(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    x_admin_key: str | None = Header(default=None, alias="X-Admin-Key"),
) -> dict:
    """Usage metrics for the Streamlit admin tab, from the audit log views.

    A tenant key (X-API-Key) sees only its own tenant; the admin key
    (X-Admin-Key) sees every tenant. Outside admin_router because the UI
    authenticates with the tenant key from its sidebar.
    """
    if x_admin_key is not None:
        auth.require_admin_key(x_admin_key)
        return metrics.get_metrics()
    tenant = auth.authenticate(x_api_key)
    return metrics.get_metrics(tenant.name)


admin_router = APIRouter(
    prefix="/admin",
    dependencies=[Depends(auth.require_admin_key)],
    tags=["admin"],
)


@admin_router.post(
    "/tenants/{tenant_id}/keys",
    response_model=CreatedApiKeyResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_tenant_key(tenant_id: int, response: Response) -> CreatedApiKeyResponse:
    """Issue a new API key for a tenant; plaintext key is returned once."""
    created = keygen.create_tenant_key(tenant_id)
    response.headers["Cache-Control"] = "no-store"
    return CreatedApiKeyResponse(
        id=created.id,
        tenant_id=created.tenant_id,
        api_key=created.api_key,
        created_at=created.created_at,
    )


@admin_router.get(
    "/tenants/{tenant_id}/keys",
    response_model=list[ApiKeyMetadataResponse],
)
def list_tenant_keys(tenant_id: int) -> list[ApiKeyMetadataResponse]:
    """List metadata (never hashes or plaintext) for a tenant's active API keys."""
    return [
        ApiKeyMetadataResponse(
            id=k.id,
            tenant_id=k.tenant_id,
            created_at=k.created_at,
        )
        for k in keygen.list_tenant_keys(tenant_id)
    ]


@admin_router.delete(
    "/tenants/{tenant_id}/keys/{key_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def revoke_tenant_key(tenant_id: int, key_id: int) -> Response:
    """Revoke a single API key belonging to a tenant."""
    keygen.revoke_key(tenant_id, key_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@admin_router.post(
    "/tenants/{tenant_id}/keys/{key_id}/rotate",
    response_model=CreatedApiKeyResponse,
)
def rotate_tenant_key(
    tenant_id: int,
    key_id: int,
    response: Response,
) -> CreatedApiKeyResponse:
    """Atomically revoke an existing key and issue a replacement; plaintext returned once."""
    rotated = keygen.rotate_tenant_key(tenant_id, key_id)
    response.headers["Cache-Control"] = "no-store"
    return CreatedApiKeyResponse(
        id=rotated.id,
        tenant_id=rotated.tenant_id,
        api_key=rotated.api_key,
        created_at=rotated.created_at,
    )


app.include_router(admin_router)
