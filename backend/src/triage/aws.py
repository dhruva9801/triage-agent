"""Typed boto3 client factories.

boto3 picks the client type from a string argument, which strict type checking
cannot fully see through. Creating clients here keeps that one suppression in
one place instead of scattered across the codebase.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import boto3
from botocore.config import Config

if TYPE_CHECKING:
    from mypy_boto3_bedrock_runtime.client import BedrockRuntimeClient
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_s3.client import S3Client
    from mypy_boto3_sqs.client import SQSClient


def bedrock_runtime_client(region: str) -> BedrockRuntimeClient:
    # No endpoint override: Bedrock has no local emulator, so every
    # environment talks to the real service.
    config = Config(
        # The first request with a new output schema compiles a grammar,
        # which AWS says can take up to ~90 s. The default 60 s would cut it off.
        read_timeout=120,
        connect_timeout=5,
        # Standard mode backs off and retries throttling and transient errors.
        retries={"mode": "standard", "max_attempts": 3},
    )
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "bedrock-runtime", region_name=region, config=config
    )


def sqs_client(region: str, endpoint_url: str | None = None) -> SQSClient:
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "sqs", region_name=region, endpoint_url=endpoint_url
    )


def s3_client(region: str, endpoint_url: str | None = None) -> S3Client:
    # Local emulators serve every bucket from one host, so address buckets by
    # path (host/bucket/key) instead of by subdomain (bucket.host/key).
    config = Config(s3={"addressing_style": "path"}) if endpoint_url else None
    return boto3.client(  # pyright: ignore[reportUnknownMemberType]
        "s3", region_name=region, endpoint_url=endpoint_url, config=config
    )


def dynamodb_table(name: str, region: str, endpoint_url: str | None = None) -> Table:
    resource = boto3.resource(  # pyright: ignore[reportUnknownMemberType]
        "dynamodb", region_name=region, endpoint_url=endpoint_url
    )
    return resource.Table(name)
