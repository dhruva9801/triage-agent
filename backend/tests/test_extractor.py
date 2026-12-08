"""The extractor against a stubbed Bedrock client.

botocore's Stubber checks every request and every canned response against the
real Bedrock API model, so a misspelled `outputConfig` key fails here, not in
AWS. Nothing leaves the machine.
"""

from __future__ import annotations

import copy
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest
from botocore.stub import Stubber

from tests.conftest import extraction_fields as valid
from triage.aws import bedrock_runtime_client
from triage.extractor import OUTPUT_SCHEMA, ExtractionError, Extractor

MODEL_ID = "us.anthropic.claude-haiku-4-5-20251001-v1:0"
POSTING = "Backend Engineer at Acme. Must have Python and AWS. Terraform is a plus."


def reply(body: dict[str, Any], stop_reason: str = "end_turn") -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": json.dumps(body)}]}},
        "stopReason": stop_reason,
        "usage": {"inputTokens": 900, "outputTokens": 120, "totalTokens": 1020},
        "metrics": {"latencyMs": 800},
    }


@dataclass
class Harness:
    extractor: Extractor
    stubber: Stubber
    sent: list[dict[str, Any]] = field(default_factory=lambda: [])


@pytest.fixture
def bedrock() -> Iterator[Harness]:
    client = bedrock_runtime_client("us-east-1")
    harness = Harness(Extractor(client, MODEL_ID), Stubber(client))

    def record(params: dict[str, Any], **_: Any) -> None:
        harness.sent.append(copy.deepcopy(params))

    client.meta.events.register("before-parameter-build.bedrock-runtime.Converse", record)
    with harness.stubber:
        yield harness
        harness.stubber.assert_no_pending_responses()


def test_returns_a_validated_extraction(bedrock: Harness) -> None:
    bedrock.stubber.add_response("converse", reply(valid()))

    extraction = bedrock.extractor.extract(POSTING)

    assert extraction.required_skills == ["Python", "AWS"]
    request = bedrock.sent[0]
    assert request["modelId"] == MODEL_ID
    assert request["inferenceConfig"]["temperature"] == 0
    schema = request["outputConfig"]["textFormat"]["structure"]["jsonSchema"]["schema"]
    assert schema == OUTPUT_SCHEMA
    # The posting is fenced off as data, never mixed into the instructions.
    assert request["messages"][0]["content"][0]["text"] == f"<posting>\n{POSTING}\n</posting>"


def test_invalid_output_gets_one_correction_turn_with_the_errors(bedrock: Harness) -> None:
    bedrock.stubber.add_response("converse", reply(valid(min_years_experience=45)))
    bedrock.stubber.add_response("converse", reply(valid(min_years_experience=4)))

    extraction = bedrock.extractor.extract(POSTING)

    assert extraction.min_years_experience == 4
    retry = bedrock.sent[1]["messages"]
    assert [m["role"] for m in retry] == ["user", "assistant", "user"]
    assert '"min_years_experience": 45' in retry[1]["content"][0]["text"]
    assert "min_years_experience: Value error" in retry[2]["content"][0]["text"]


def test_gives_up_after_the_correction_turn_fails_too(bedrock: Harness) -> None:
    for _ in range(2):
        bedrock.stubber.add_response("converse", reply(valid(title=" ")))

    with pytest.raises(ExtractionError, match="title"):
        bedrock.extractor.extract(POSTING)


def test_truncated_output_fails_at_once_without_a_correction_turn(bedrock: Harness) -> None:
    bedrock.stubber.add_response("converse", reply(valid(), stop_reason="max_tokens"))

    with pytest.raises(ExtractionError, match="max_tokens"):
        bedrock.extractor.extract(POSTING)

    assert len(bedrock.sent) == 1
