"""Producer side of the work queue: the API enqueues, the worker consumes."""

from __future__ import annotations

from typing import TYPE_CHECKING

from triage.core.messages import WorkMessage

if TYPE_CHECKING:
    from mypy_boto3_sqs.client import SQSClient


class WorkQueue:
    def __init__(self, sqs: SQSClient, queue_url: str) -> None:
        self._sqs = sqs
        self._queue_url = queue_url

    def send(self, message: WorkMessage) -> None:
        self._sqs.send_message(QueueUrl=self._queue_url, MessageBody=message.model_dump_json())
