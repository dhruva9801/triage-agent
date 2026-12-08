from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from moto import mock_aws

from tests.conftest import extraction_fields
from triage.aws import dynamodb_table, s3_client
from triage.core.messages import WorkMessage
from triage.core.models import Extraction, Posting, Source, Status
from triage.pipeline import LeaseHeldError, Pipeline, Stage, default_stages
from triage.store import LeaseLostError, PostingStore

REGION, BUCKET, USER = "us-east-1", "triage-raw-test", "user-a"


@pytest.fixture
def store() -> Iterator[PostingStore]:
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
        yield PostingStore(table, s3, BUCKET)


class Stages:
    """Recording stand-ins for the real stages; `broken` ones raise."""

    def __init__(self, broken: set[Status] | None = None) -> None:
        self.calls: Counter[Status] = Counter()
        self.broken = broken or set()

    def as_mapping(self) -> dict[Status, tuple[Status, Stage]]:
        order = [Status.PENDING, Status.FETCHED, Status.EXTRACTED, Status.ANALYZED]
        return {cur: (nxt, self._stage(cur)) for cur, nxt in zip(order, order[1:], strict=False)}

    def _stage(self, status: Status) -> Stage:
        def run(posting: Posting) -> dict[str, Any]:
            self.calls[status] += 1
            if status in self.broken:
                raise RuntimeError(f"{status} broke")
            return {}

        return run


class FakeExtractor:
    """Stands in for Bedrock: counts calls, returns a fixed extraction."""

    def __init__(self) -> None:
        self.calls = 0
        self.result = Extraction.model_validate(extraction_fields())

    def extract(self, posting_text: str) -> Extraction:
        self.calls += 1
        return self.result


def submit(store: PostingStore) -> WorkMessage:
    posting = Posting.new(USER, Source.MANUAL)
    store.put_raw(USER, posting.posting_id, "Backend engineer, Python and AWS.")
    store.create(posting)
    return WorkMessage(user_sub=USER, posting_id=posting.posting_id)


def pipeline(store: PostingStore, stages: Stages, max_attempts: int = 3) -> Pipeline:
    return Pipeline(store, stages.as_mapping(), max_attempts=max_attempts, lease_seconds=60)


def status_of(store: PostingStore, message: WorkMessage) -> Posting:
    posting = store.get(message.user_sub, message.posting_id)
    assert posting is not None
    return posting


def test_happy_path_runs_every_stage_once_and_releases_the_lease(store: PostingStore) -> None:
    message, stages = submit(store), Stages()

    pipeline(store, stages).run(message)

    posting = status_of(store, message)
    assert posting.status is Status.ANALYZED
    assert posting.attempt_count == 1
    assert stages.calls == {Status.PENDING: 1, Status.FETCHED: 1, Status.EXTRACTED: 1}
    raw = dynamodb_table("triage", REGION).get_item(
        Key={"PK": f"USER#{USER}", "SK": f"POSTING#{message.posting_id}"}
    )
    assert "lease_owner" not in raw.get("Item", {})


def test_duplicate_delivery_after_finishing_does_nothing(store: PostingStore) -> None:
    message, stages = submit(store), Stages()
    pipeline(store, stages).run(message)

    pipeline(store, stages).run(message)

    assert sum(stages.calls.values()) == 3
    assert status_of(store, message).attempt_count == 1


def test_a_held_lease_makes_the_second_worker_back_off(store: PostingStore) -> None:
    message, stages = submit(store), Stages()
    store.claim(USER, message.posting_id, "other-worker", datetime.now(UTC), lease_seconds=60)

    with pytest.raises(LeaseHeldError):
        pipeline(store, stages).run(message)
    assert sum(stages.calls.values()) == 0


def test_an_expired_lease_can_be_taken_over(store: PostingStore) -> None:
    message, stages = submit(store), Stages()
    an_hour_ago = datetime.now(UTC) - timedelta(hours=1)
    store.claim(USER, message.posting_id, "crashed-worker", an_hour_ago, lease_seconds=60)

    pipeline(store, stages).run(message)

    assert status_of(store, message).status is Status.ANALYZED


def test_a_retry_resumes_from_the_last_finished_stage(store: PostingStore) -> None:
    message = submit(store)
    with pytest.raises(RuntimeError):
        pipeline(store, Stages(broken={Status.FETCHED})).run(message)

    failed_once = status_of(store, message)
    assert failed_once.status is Status.FETCHED
    assert failed_once.last_error == "RuntimeError: FETCHED broke"

    retry = Stages()
    pipeline(store, retry).run(message)

    assert status_of(store, message).status is Status.ANALYZED
    assert Status.PENDING not in retry.calls  # fetch was not repeated


def test_the_last_allowed_attempt_records_failed_instead_of_raising(store: PostingStore) -> None:
    message, stages = submit(store), Stages(broken={Status.PENDING})

    for _ in range(2):
        with pytest.raises(RuntimeError):
            pipeline(store, stages).run(message)
    pipeline(store, stages).run(message)  # third attempt: no exception, so SQS deletes it

    posting = status_of(store, message)
    assert posting.status is Status.FAILED
    assert posting.attempt_count == 3
    assert posting.last_error == "RuntimeError: PENDING broke"


def test_a_message_for_a_missing_posting_is_dropped(store: PostingStore) -> None:
    ghost = WorkMessage(user_sub=USER, posting_id="01J9Z3K8Q5V7X2M4N6P8R0T2W4")

    pipeline(store, Stages()).run(ghost)  # returns: nothing to retry


def test_only_the_lease_holder_can_record_progress(store: PostingStore) -> None:
    message = submit(store)
    posting = store.claim(USER, message.posting_id, "worker-1", datetime.now(UTC), 60)
    assert posting is not None

    with pytest.raises(LeaseLostError):
        store.advance(posting, "worker-2", Status.FETCHED)
    assert status_of(store, message).status is Status.PENDING


def test_default_fetch_fails_when_the_text_is_missing(store: PostingStore) -> None:
    posting = Posting.new(USER, Source.MANUAL)
    store.create(posting)  # no put_raw
    message = WorkMessage(user_sub=USER, posting_id=posting.posting_id)
    real = Pipeline(store, default_stages(store, FakeExtractor()), max_attempts=3, lease_seconds=60)

    with pytest.raises(Exception, match="NoSuchKey"):
        real.run(message)
    assert status_of(store, message).status is Status.PENDING


def test_the_extraction_is_saved_with_the_status_and_reads_back(store: PostingStore) -> None:
    message, extractor = submit(store), FakeExtractor()

    Pipeline(store, default_stages(store, extractor), max_attempts=3, lease_seconds=60).run(message)

    posting = status_of(store, message)
    assert posting.status is Status.ANALYZED
    # Round-trips through DynamoDB (which returns numbers as Decimal).
    assert posting.extraction == extractor.result


def test_a_retry_after_extraction_never_pays_for_the_model_again(store: PostingStore) -> None:
    message, extractor = submit(store), FakeExtractor()
    stages = default_stages(store, extractor)

    def broken_analyze(posting: Posting) -> dict[str, Any]:
        raise RuntimeError("analysis broke")

    with pytest.raises(RuntimeError):
        failing = {**stages, Status.EXTRACTED: (Status.ANALYZED, broken_analyze)}
        Pipeline(store, failing, max_attempts=3, lease_seconds=60).run(message)
    assert status_of(store, message).extraction == extractor.result

    Pipeline(store, stages, max_attempts=3, lease_seconds=60).run(message)

    assert status_of(store, message).status is Status.ANALYZED
    assert extractor.calls == 1
