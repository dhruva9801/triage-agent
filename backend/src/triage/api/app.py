"""HTTP API.

`/health` returns the commit SHA baked into the image at build time. The
deploy pipeline's smoke test compares it with the commit it just shipped,
which proves the new code is live rather than merely that something answers.
"""

from __future__ import annotations

from fastapi import FastAPI

from triage.api.auth import CurrentUser
from triage.api.postings import router as postings_router
from triage.config import get_settings

settings = get_settings()

# Interactive docs only run locally. The deployed API does not publish its
# schema.
_is_local = settings.environment == "local"

app = FastAPI(
    title="Job Posting Triage Agent",
    version="0.1.0",
    docs_url="/docs" if _is_local else None,
    redoc_url=None,
    openapi_url="/openapi.json" if _is_local else None,
)
app.include_router(postings_router)


@app.get("/health")
def health() -> dict[str, str]:
    """Unauthenticated liveness check. Returns the deployed commit SHA."""
    return {"status": "ok", "version": settings.git_sha}


@app.get("/me")
def me(user_sub: CurrentUser) -> dict[str, str]:
    """The authenticated caller's user ID. Proves auth works end to end."""
    return {"sub": user_sub}
