"""Posting routes: submit a posting, list yours, read one.

Submitting does no model work. It records the posting, enqueues its ID and
returns 202 Accepted in milliseconds; the worker does the slow part. The
caller polls GET /postings/{id} to watch the status move.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta
from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response, status
from pydantic import BaseModel, ConfigDict, StringConstraints

from triage.api.auth import CurrentUser
from triage.aws import dynamodb_table, s3_client, sqs_client
from triage.config import Settings, get_settings
from triage.core.messages import ULID_PATTERN, WorkMessage
from triage.core.models import Posting, Source, Status
from triage.store import PostingStore
from triage.work_queue import WorkQueue

router = APIRouter(prefix="/postings", tags=["postings"])


class PostingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Bounded both ways: too short is not a posting, too long is a cost and
    # abuse risk once the text is sent to a model.
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=50, max_length=50_000)]


class PostingOut(BaseModel):
    """What callers see. Internal fields (owner, attempt counter) stay hidden."""

    posting_id: str
    source: Source
    url: str | None
    status: Status
    last_error: str | None
    created_at: datetime
    updated_at: datetime


@lru_cache
def get_store() -> PostingStore:
    settings = get_settings()
    if settings.table_name is None or settings.raw_bucket is None:
        raise RuntimeError("TABLE_NAME and RAW_BUCKET must be set")
    return PostingStore(
        dynamodb_table(settings.table_name, settings.aws_region, settings.dynamodb_endpoint_url),
        s3_client(settings.aws_region, settings.s3_endpoint_url),
        settings.raw_bucket,
    )


@lru_cache
def get_queue() -> WorkQueue:
    settings = get_settings()
    if settings.work_queue_url is None:
        raise RuntimeError("WORK_QUEUE_URL must be set")
    return WorkQueue(
        sqs_client(settings.aws_region, settings.sqs_endpoint_url), settings.work_queue_url
    )


Store = Annotated[PostingStore, Depends(get_store)]
Queue = Annotated[WorkQueue, Depends(get_queue)]
PostingId = Annotated[str, Path(pattern=ULID_PATTERN)]


def _seconds_until_utc_midnight(now: datetime) -> int:
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time.min, tzinfo=UTC)
    return int((tomorrow - now).total_seconds())


@router.post("", status_code=status.HTTP_202_ACCEPTED)
def submit_posting(
    body: PostingIn,
    user_sub: CurrentUser,
    store: Store,
    queue: Queue,
    settings: Annotated[Settings, Depends(get_settings)],
    response: Response,
) -> PostingOut:
    now = datetime.now(UTC)
    if not store.consume_quota(user_sub, now.date(), settings.daily_quota):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"daily limit of {settings.daily_quota} postings reached",
            headers={"Retry-After": str(_seconds_until_utc_midnight(now))},
        )

    posting = Posting.new(user_sub, Source.MANUAL)
    # Text first, then the record, then the message: at every point where
    # this can fail, nothing refers to data that does not exist yet. If the
    # enqueue fails, the posting waits in PENDING for the reconciler.
    store.put_raw(user_sub, posting.posting_id, body.text)
    store.create(posting)
    queue.send(WorkMessage(user_sub=user_sub, posting_id=posting.posting_id))

    response.headers["Location"] = f"/postings/{posting.posting_id}"
    return PostingOut.model_validate(posting.model_dump())


@router.get("")
def list_postings(user_sub: CurrentUser, store: Store) -> list[PostingOut]:
    return [PostingOut.model_validate(p.model_dump()) for p in store.list_for_user(user_sub)]


@router.get("/{posting_id}")
def get_posting(posting_id: PostingId, user_sub: CurrentUser, store: Store) -> PostingOut:
    posting = store.get(user_sub, posting_id)
    # Someone else's posting is indistinguishable from a missing one: 404,
    # never 403, so IDs cannot be probed for existence.
    if posting is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="posting not found")
    return PostingOut.model_validate(posting.model_dump())
