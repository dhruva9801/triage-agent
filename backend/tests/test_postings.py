from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from moto import mock_aws

from triage.api.app import app
from triage.api.auth import current_user
from triage.api.postings import get_queue, get_store
from triage.aws import dynamodb_table, s3_client, sqs_client
from triage.config import get_settings
from triage.store import PostingStore
from triage.work_queue import WorkQueue

REGION, BUCKET = "us-east-1", "triage-raw-test"
POSTING_TEXT = "Backend engineer. Python, FastAPI, AWS Lambda, DynamoDB. 2+ years. " * 3


class Harness:
    """The API wired to in-memory AWS, signed in as a switchable user."""

    def __init__(self, store: PostingStore, queue_url: str) -> None:
        self.store = store
        self.queue_url = queue_url
        self.user = "user-a"
        self.client = TestClient(app)

    def queued_bodies(self) -> list[dict[str, str]]:
        sqs = sqs_client(REGION)
        messages = sqs.receive_message(QueueUrl=self.queue_url, MaxNumberOfMessages=10)
        return [json.loads(m.get("Body", "{}")) for m in messages.get("Messages", [])]

    def submit(self, text: str = POSTING_TEXT) -> int:
        return self.client.post("/postings", json={"text": text}).status_code


@pytest.fixture
def api() -> Iterator[Harness]:
    with mock_aws():
        table = dynamodb_table("triage", REGION)
        table.meta.client.create_table(
            TableName="triage",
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
        s3 = s3_client(REGION)
        s3.create_bucket(Bucket=BUCKET)
        sqs = sqs_client(REGION)
        queue_url = sqs.create_queue(QueueName="triage-work")["QueueUrl"]

        harness = Harness(PostingStore(table, s3, BUCKET), queue_url)
        app.dependency_overrides[get_store] = lambda: harness.store
        app.dependency_overrides[get_queue] = lambda: WorkQueue(sqs, queue_url)
        app.dependency_overrides[current_user] = lambda: harness.user
        app.dependency_overrides[get_settings] = lambda: replace(get_settings(), daily_quota=2)
        yield harness
        app.dependency_overrides.clear()


def test_submit_records_the_posting_and_enqueues_only_ids(api: Harness) -> None:
    response = api.client.post("/postings", json={"text": POSTING_TEXT})

    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "PENDING"
    assert "user_sub" not in body
    assert response.headers["Location"] == f"/postings/{body['posting_id']}"
    assert api.store.get_raw("user-a", body["posting_id"]) == POSTING_TEXT.strip()
    assert api.queued_bodies() == [{"user_sub": "user-a", "posting_id": body["posting_id"]}]


def test_daily_quota_returns_429_with_retry_after(api: Harness) -> None:
    assert [api.submit(), api.submit()] == [202, 202]

    response = api.client.post("/postings", json={"text": POSTING_TEXT})

    assert response.status_code == 429
    assert 0 < int(response.headers["Retry-After"]) <= 86_400
    assert len(api.queued_bodies()) == 2


@pytest.mark.parametrize("payload", [{"text": "too short"}, {"text": "x" * 50_001}, {}])
def test_invalid_bodies_are_rejected_without_using_quota(
    api: Harness, payload: dict[str, str]
) -> None:
    assert api.client.post("/postings", json=payload).status_code == 422
    assert [api.submit(), api.submit()] == [202, 202]


def test_users_only_see_their_own_postings(api: Harness) -> None:
    posting_id = api.client.post("/postings", json={"text": POSTING_TEXT}).json()["posting_id"]

    assert api.client.get(f"/postings/{posting_id}").status_code == 200
    assert [p["posting_id"] for p in api.client.get("/postings").json()] == [posting_id]

    api.user = "user-b"
    assert api.client.get(f"/postings/{posting_id}").status_code == 404
    assert api.client.get("/postings").json() == []


def test_malformed_posting_id_is_rejected(api: Harness) -> None:
    assert api.client.get("/postings/not-a-ulid").status_code == 422
