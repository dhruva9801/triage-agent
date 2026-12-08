from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any, cast

import pytest
from pydantic import ValidationError

from tests.conftest import extraction_fields as valid
from triage.core.models import MAX_ITEM_CHARS, Extraction
from triage.extractor import OUTPUT_SCHEMA


def test_a_valid_extraction_parses() -> None:
    assert Extraction.model_validate(valid()).required_skills == ["Python", "AWS"]


def test_lists_are_trimmed_and_deduplicated_ignoring_case() -> None:
    extraction = Extraction.model_validate(valid(required_skills=[" Python", "python", "", "SQL"]))

    assert extraction.required_skills == ["Python", "SQL"]


def test_a_required_skill_is_dropped_from_preferred() -> None:
    extraction = Extraction.model_validate(
        valid(required_skills=["Python"], preferred_skills=["python", "Go"])
    )

    assert extraction.preferred_skills == ["Go"]


@pytest.mark.parametrize(
    ("overrides", "field"),
    [
        ({"title": "   "}, "title"),
        ({"min_years_experience": 45}, "min_years_experience"),
        ({"min_years_experience": -1}, "min_years_experience"),
        ({"required_skills": ["x" * (MAX_ITEM_CHARS + 1)]}, "required_skills"),
        ({"seniority": "principal"}, "seniority"),
        ({"salary": "100k"}, "salary"),
    ],
)
def test_rule_violations_are_rejected_naming_the_field(
    overrides: dict[str, Any], field: str
) -> None:
    with pytest.raises(ValidationError) as caught:
        Extraction.model_validate(valid(**overrides))

    assert caught.value.errors()[0]["loc"][0] == field


# Bedrock's constrained decoding accepts only a subset of JSON Schema, and a
# schema it rejects fails every extraction at runtime. These limits come from
# the Bedrock structured-output docs; checking them here turns a production
# outage into a failed test.
ALLOWED_KEYWORDS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "items",
    "enum",
    "anyOf",
    "$ref",
    "$defs",
    "title",
    "description",
}
MAX_UNION_PROPERTIES = 16


def _schema_nodes(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for key in ("properties", "$defs"):
        for child in cast(dict[str, dict[str, Any]], node.get(key, {})).values():
            yield from _schema_nodes(child)
    if "items" in node:
        yield from _schema_nodes(cast(dict[str, Any], node["items"]))
    for option in cast(list[dict[str, Any]], node.get("anyOf", [])):
        yield from _schema_nodes(option)


def test_the_output_schema_stays_within_what_bedrock_accepts() -> None:
    schema = cast(dict[str, Any], json.loads(OUTPUT_SCHEMA))
    unions = 0

    for node in _schema_nodes(schema):
        assert set(node) <= ALLOWED_KEYWORDS, f"unsupported keyword in {node}"
        if node.get("type") == "object":
            # Bedrock requires this on every object; and with every property
            # required, the model has to answer each one explicitly.
            assert node.get("additionalProperties") is False
            assert set(node["required"]) == set(node["properties"])
        unions += "anyOf" in node

    assert unions <= MAX_UNION_PROPERTIES
