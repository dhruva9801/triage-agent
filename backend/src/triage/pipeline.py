"""The posting pipeline: a small state machine the worker runs per message.

    PENDING --fetch--> FETCHED --extract--> EXTRACTED --analyze--> ANALYZED
         \\________________ any stage fails too often ________________> FAILED

SQS delivers at least once, so the same message can arrive twice, or arrive
while another worker is still busy with it. The pipeline is safe anyway:

- A worker must first claim a lease on the posting (one conditional write).
  Only one worker holds it at a time; a duplicate delivery finds the posting
  leased or already finished and backs off.
- Each finished stage is saved before the next one starts, and only by the
  lease holder. A retry resumes from the last saved stage, so paid model
  calls in earlier stages are never repeated.
- Expected failures are retried by SQS, then recorded as FAILED on the last
  allowed attempt. The dead-letter queue only ever receives messages whose
  bookkeeping itself failed, which is what its alarm is for.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from aws_lambda_powertools import Logger

from triage.core.messages import WorkMessage
from triage.core.models import TERMINAL, Extraction, Posting, Source, Status
from triage.store import LeaseLostError, PostingStore

logger = Logger(service="triage-worker")

# A stage does its work and returns the fields to save with its status
# change: {} when it has nothing to store.
Stage = Callable[[Posting], dict[str, Any]]


class PostingExtractor(Protocol):
    """What the extract stage needs. The Bedrock `Extractor` is one; tests use fakes."""

    def extract(self, posting_text: str) -> Extraction: ...


class LeaseHeldError(Exception):
    """Another worker holds the lease; SQS will redeliver the message later."""


def default_stages(
    store: PostingStore, extractor: PostingExtractor
) -> dict[Status, tuple[Status, Stage]]:
    """Each status maps to (next status, the work that gets it there)."""

    def fetch(posting: Posting) -> dict[str, Any]:
        # Manual postings arrive with their text. Reading it here makes a
        # missing object fail at the first stage, not halfway through.
        if posting.source is not Source.MANUAL:
            raise NotImplementedError(f"source {posting.source} is not supported yet")
        store.get_raw(posting.user_sub, posting.posting_id)
        return {}

    def extract(posting: Posting) -> dict[str, Any]:
        text = store.get_raw(posting.user_sub, posting.posting_id)
        extraction = extractor.extract(text)
        return {"extraction": extraction.model_dump(mode="json")}

    def analyze(posting: Posting) -> dict[str, Any]:
        logger.info("analysis not implemented yet", extra={"posting_id": posting.posting_id})
        return {}

    return {
        Status.PENDING: (Status.FETCHED, fetch),
        Status.FETCHED: (Status.EXTRACTED, extract),
        Status.EXTRACTED: (Status.ANALYZED, analyze),
    }


@dataclass(frozen=True)
class Pipeline:
    store: PostingStore
    stages: Mapping[Status, tuple[Status, Stage]]
    max_attempts: int
    lease_seconds: int

    def run(self, message: WorkMessage) -> None:
        """Advance one posting as far as it can go.

        Returns normally when the message is done with (finished, recorded
        as FAILED, or nothing to do). Raises when SQS should redeliver it.
        """
        owner = uuid.uuid4().hex
        log = {"posting_id": message.posting_id, "user_sub": message.user_sub}
        posting = self.store.claim(
            message.user_sub, message.posting_id, owner, datetime.now(UTC), self.lease_seconds
        )

        if posting is None:
            current = self.store.get(message.user_sub, message.posting_id)
            if current is None:
                logger.warning("posting not found; dropping message", extra=log)
                return
            if current.status in TERMINAL:
                logger.info("posting already finished; duplicate delivery", extra=log)
                return
            raise LeaseHeldError(message.posting_id)

        log["attempt"] = str(posting.attempt_count)
        if posting.attempt_count > self.max_attempts:
            # Earlier attempts died without recording anything (a timeout or
            # crash still counts as an attempt): stop here.
            self.store.record_failure(posting, owner, "gave up: too many attempts", final=True)
            logger.error("posting failed: too many attempts", extra=log)
            return

        try:
            while posting.status not in TERMINAL:
                next_status, stage = self.stages[posting.status]
                fields = stage(posting)
                posting = self.store.advance(
                    posting, owner, next_status, fields=fields, release=next_status in TERMINAL
                )
                logger.info("stage complete", extra={**log, "status": posting.status.value})
        except LeaseLostError:
            # Our lease expired and another worker took over: its progress wins.
            logger.warning("lease lost; leaving the posting to its new owner", extra=log)
            raise
        except Exception as exc:
            final = posting.attempt_count >= self.max_attempts
            self.store.record_failure(posting, owner, f"{type(exc).__name__}: {exc}", final=final)
            if final:
                logger.exception("posting failed: out of attempts", extra=log)
                return
            raise
