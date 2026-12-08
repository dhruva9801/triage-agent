"""Runtime configuration, read from environment variables.

Nothing environment-specific is hardcoded, so the same image runs under Docker
Compose and on Lambda. Terraform sets these on Lambda; docker-compose.yml sets
them locally.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache


def running_on_lambda() -> bool:
    """Lambda always sets this variable; nothing else does."""
    return "AWS_LAMBDA_FUNCTION_NAME" in os.environ


@dataclass(frozen=True)
class Settings:
    environment: str
    aws_region: str
    git_sha: str
    work_queue_url: str | None
    table_name: str | None
    raw_bucket: str | None
    cognito_user_pool_id: str | None
    cognito_client_id: str | None
    # Worker: the Bedrock inference profile used for extraction. Configuration,
    # not code, so a model change is a one-line deploy checked by the evals.
    bedrock_model_id: str | None
    # Postings one user may submit per UTC day. Each one costs model calls.
    daily_quota: int
    # Worker: tries per posting before it is marked FAILED. Must not exceed the
    # queue's maxReceiveCount, or work reaches the DLQ before it is recorded.
    max_attempts: int
    # Worker: how long a claim on a posting lasts. Longer than the worker's
    # timeout, so a lease never expires while its holder is still running.
    lease_seconds: int
    # Local only: point boto3 at the emulators in docker-compose.yml.
    sqs_endpoint_url: str | None
    dynamodb_endpoint_url: str | None
    s3_endpoint_url: str | None


def _optional(name: str) -> str | None:
    return os.environ.get(name) or None


@lru_cache
def get_settings() -> Settings:
    settings = Settings(
        environment=os.environ.get("TRIAGE_ENV", "local"),
        aws_region=os.environ.get("AWS_REGION", "us-east-1"),
        git_sha=os.environ.get("GIT_SHA", "dev"),
        work_queue_url=_optional("WORK_QUEUE_URL"),
        table_name=_optional("TABLE_NAME"),
        raw_bucket=_optional("RAW_BUCKET"),
        cognito_user_pool_id=_optional("COGNITO_USER_POOL_ID"),
        cognito_client_id=_optional("COGNITO_CLIENT_ID"),
        bedrock_model_id=_optional("BEDROCK_MODEL_ID"),
        daily_quota=int(os.environ.get("DAILY_QUOTA", "20")),
        max_attempts=int(os.environ.get("MAX_ATTEMPTS", "3")),
        lease_seconds=int(os.environ.get("LEASE_SECONDS", "360")),
        sqs_endpoint_url=_optional("SQS_ENDPOINT_URL"),
        dynamodb_endpoint_url=_optional("DYNAMODB_ENDPOINT_URL"),
        s3_endpoint_url=_optional("S3_ENDPOINT_URL"),
    )
    _refuse_local_overrides_on_lambda(settings)
    return settings


def _refuse_local_overrides_on_lambda(settings: Settings) -> None:
    """Fail at startup if a local-only override leaks into a deployed function.

    A stray endpoint override on Lambda would silently send work and data to
    an address that does not exist. Misconfiguration should crash loudly at
    cold start, not degrade quietly at 2am.
    """
    overrides = {
        "SQS_ENDPOINT_URL": settings.sqs_endpoint_url,
        "DYNAMODB_ENDPOINT_URL": settings.dynamodb_endpoint_url,
        "S3_ENDPOINT_URL": settings.s3_endpoint_url,
    }
    leaked = [name for name, value in overrides.items() if value is not None]
    if running_on_lambda() and leaked:
        raise RuntimeError(f"local-only settings must not be set on Lambda: {', '.join(leaked)}")
