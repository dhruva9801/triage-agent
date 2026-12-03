"""Create the DynamoDB table and S3 bucket in the local emulator.

Terraform creates the real ones in AWS. Locally, the emulator starts empty on
every `docker compose up`, so a one-shot container runs this first. The key
schema must match infra/main/data.tf.

Run with: python -m triage.local_setup
"""

from __future__ import annotations

from triage.aws import dynamodb_table, s3_client
from triage.config import get_settings


def main() -> None:
    settings = get_settings()
    if settings.dynamodb_endpoint_url is None or settings.s3_endpoint_url is None:
        raise SystemExit("refusing to run: only for local emulators (endpoint URLs unset)")
    if settings.table_name is None or settings.raw_bucket is None:
        raise SystemExit("TABLE_NAME and RAW_BUCKET must be set")

    client = dynamodb_table(
        settings.table_name, settings.aws_region, settings.dynamodb_endpoint_url
    ).meta.client
    if settings.table_name not in client.list_tables()["TableNames"]:
        client.create_table(
            TableName=settings.table_name,
            BillingMode="PAY_PER_REQUEST",
            KeySchema=[
                {"AttributeName": "PK", "KeyType": "HASH"},
                {"AttributeName": "SK", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "PK", "AttributeType": "S"},
                {"AttributeName": "SK", "AttributeType": "S"},
            ],
        )

    s3 = s3_client(settings.aws_region, settings.s3_endpoint_url)
    if settings.raw_bucket not in [b.get("Name") for b in s3.list_buckets().get("Buckets", [])]:
        s3.create_bucket(Bucket=settings.raw_bucket)

    print(f"ready: table {settings.table_name}, bucket {settings.raw_bucket}")  # noqa: T201


if __name__ == "__main__":
    main()
