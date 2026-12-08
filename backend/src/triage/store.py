"""Persistence for postings: one DynamoDB table plus one S3 bucket.

Single-table layout, every item partitioned by the owner's Cognito `sub`:

    PK = USER#<sub>   SK = POSTING#<ulid>       one posting
    PK = USER#<sub>   SK = QUOTA#<yyyy-mm-dd>   that day's submission counter

Every read and write takes the user's `sub` and builds the key from it, so no
method can reach another tenant's items. Raw posting text lives in S3 under
raw/<sub>/<id>.txt: it can be large, and DynamoDB items cap at 400 KB.

Worker writes are fenced by a lease: a posting carries `lease_owner` and
`lease_until` while a worker holds it, and every state change is conditional
on the caller still being the owner.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from triage.aws import dynamodb_table, s3_client
from triage.core.models import Posting, Status

if TYPE_CHECKING:
    from mypy_boto3_dynamodb.service_resource import Table
    from mypy_boto3_s3.client import S3Client

    from triage.config import Settings


class PostingExistsError(Exception):
    """A posting with this ID already exists for this user."""


class LeaseLostError(Exception):
    """The caller no longer holds the lease on this posting."""


def _pk(user_sub: str) -> str:
    return f"USER#{user_sub}"


def _key(user_sub: str, posting_id: str) -> dict[str, str]:
    return {"PK": _pk(user_sub), "SK": f"POSTING#{posting_id}"}


def raw_key(user_sub: str, posting_id: str) -> str:
    return f"raw/{user_sub}/{posting_id}.txt"


class PostingStore:
    def __init__(self, table: Table, s3: S3Client, bucket: str) -> None:
        self._table = table
        self._s3 = s3
        self._bucket = bucket
        self._conditional_failed = table.meta.client.exceptions.ConditionalCheckFailedException

    @classmethod
    def from_settings(cls, settings: Settings) -> PostingStore:
        if settings.table_name is None or settings.raw_bucket is None:
            raise RuntimeError("TABLE_NAME and RAW_BUCKET must be set")
        return cls(
            dynamodb_table(
                settings.table_name, settings.aws_region, settings.dynamodb_endpoint_url
            ),
            s3_client(settings.aws_region, settings.s3_endpoint_url),
            settings.raw_bucket,
        )

    # ---- API side ----------------------------------------------------------------

    def create(self, posting: Posting) -> None:
        """Insert a new posting. Never overwrites: a retried request with the
        same ID fails instead of silently resetting the posting's progress."""
        item = {
            **_key(posting.user_sub, posting.posting_id),
            **posting.model_dump(mode="json", exclude_none=True),
        }
        try:
            self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(PK)")
        except self._conditional_failed as exc:
            raise PostingExistsError(posting.posting_id) from exc

    def get(self, user_sub: str, posting_id: str) -> Posting | None:
        item = self._table.get_item(Key=_key(user_sub, posting_id)).get("Item")
        return None if item is None else Posting.model_validate(item)

    def list_for_user(self, user_sub: str, limit: int = 50) -> list[Posting]:
        """The user's most recent postings, newest first (ULIDs sort by time)."""
        response = self._table.query(
            KeyConditionExpression="PK = :pk AND begins_with(SK, :prefix)",
            ExpressionAttributeValues={":pk": _pk(user_sub), ":prefix": "POSTING#"},
            ScanIndexForward=False,
            Limit=limit,
        )
        return [Posting.model_validate(item) for item in response.get("Items", [])]

    def consume_quota(self, user_sub: str, day: date, limit: int) -> bool:
        """Count one submission against the user's daily limit.

        One atomic conditional update: two concurrent requests can never both
        take the last slot. Returns False, and counts nothing, when the limit
        is reached. The counter deletes itself via TTL a day after it ends.
        """
        expires = datetime.combine(day + timedelta(days=2), time.min, tzinfo=UTC)
        try:
            self._table.update_item(
                Key={"PK": _pk(user_sub), "SK": f"QUOTA#{day.isoformat()}"},
                UpdateExpression="ADD used :one SET expires_at = :expires",
                ConditionExpression="attribute_not_exists(used) OR used < :limit",
                ExpressionAttributeValues={
                    ":one": 1,
                    ":limit": limit,
                    ":expires": int(expires.timestamp()),
                },
            )
        except self._conditional_failed:
            return False
        return True

    def put_raw(self, user_sub: str, posting_id: str, text: str) -> None:
        self._s3.put_object(
            Bucket=self._bucket,
            Key=raw_key(user_sub, posting_id),
            Body=text.encode(),
            ContentType="text/plain; charset=utf-8",
        )

    def get_raw(self, user_sub: str, posting_id: str) -> str:
        response = self._s3.get_object(Bucket=self._bucket, Key=raw_key(user_sub, posting_id))
        return response["Body"].read().decode()

    # ---- worker side ---------------------------------------------------------------

    def claim(
        self, user_sub: str, posting_id: str, owner: str, now: datetime, lease_seconds: int
    ) -> Posting | None:
        """Take the lease on a posting and count one attempt, atomically.

        Succeeds only if the posting exists, is not finished, and nobody holds
        an unexpired lease. Returns None otherwise: the caller decides whether
        that means "duplicate delivery" or "someone else is working on it".
        """
        try:
            response = self._table.update_item(
                Key=_key(user_sub, posting_id),
                UpdateExpression=(
                    "SET lease_owner = :owner, lease_until = :until, updated_at = :now_iso "
                    "ADD attempt_count :one"
                ),
                ConditionExpression=(
                    "attribute_exists(PK) AND NOT (#status IN (:analyzed, :failed)) "
                    "AND (attribute_not_exists(lease_until) OR lease_until < :now)"
                ),
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues={
                    ":owner": owner,
                    ":until": int(now.timestamp()) + lease_seconds,
                    ":now": int(now.timestamp()),
                    ":now_iso": now.isoformat(),
                    ":one": 1,
                    ":analyzed": Status.ANALYZED.value,
                    ":failed": Status.FAILED.value,
                },
                ReturnValues="ALL_NEW",
            )
        except self._conditional_failed:
            return None
        return Posting.model_validate(response.get("Attributes", {}))

    def advance(
        self,
        posting: Posting,
        owner: str,
        new_status: Status,
        *,
        fields: Mapping[str, Any] | None = None,
        release: bool = False,
    ) -> Posting:
        """Record that `posting` finished its current stage.

        `fields` (the stage's output) is saved in the same write as the status
        change, so a stage's result and its completion land together or not at
        all: a crash can never leave EXTRACTED without an extraction.
        """
        update = "SET #status = :new, updated_at = :now"
        names: dict[str, str] = {}
        values: dict[str, Any] = {":new": new_status.value}
        # Placeholders for every name and value: no field can collide with a
        # DynamoDB reserved word or inject expression syntax.
        for i, (name, value) in enumerate((fields or {}).items()):
            update += f", #f{i} = :f{i}"
            names[f"#f{i}"] = name
            values[f":f{i}"] = value
        if release:
            update += " REMOVE lease_owner, lease_until"
        return self._fenced_update(posting, owner, update, values, names)

    def record_failure(self, posting: Posting, owner: str, error: str, *, final: bool) -> Posting:
        """Store the error and release the lease. `final` also marks it FAILED."""
        update = "SET last_error = :error, updated_at = :now"
        values: dict[str, Any] = {":error": error[:500]}
        if final:
            update += ", #status = :failed"
            values[":failed"] = Status.FAILED.value
        return self._fenced_update(
            posting, owner, update + " REMOVE lease_owner, lease_until", values
        )

    def _fenced_update(
        self,
        posting: Posting,
        owner: str,
        update: str,
        values: dict[str, Any],
        names: dict[str, str] | None = None,
    ) -> Posting:
        """Apply `update` only if `owner` still holds the lease and the status
        has not moved since `posting` was read. A worker whose lease expired
        can therefore never overwrite newer progress made by another worker."""
        try:
            response = self._table.update_item(
                Key=_key(posting.user_sub, posting.posting_id),
                UpdateExpression=update,
                ConditionExpression="lease_owner = :owner AND #status = :expected",
                ExpressionAttributeNames={**(names or {}), "#status": "status"},
                ExpressionAttributeValues={
                    **values,
                    ":owner": owner,
                    ":expected": posting.status.value,
                    ":now": datetime.now(UTC).isoformat(),
                },
                ReturnValues="ALL_NEW",
            )
        except self._conditional_failed as exc:
            raise LeaseLostError(posting.posting_id) from exc
        return Posting.model_validate(response.get("Attributes", {}))
