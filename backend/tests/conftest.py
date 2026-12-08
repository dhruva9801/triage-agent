from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Any

import pytest

# Tests must never reach real AWS. Fake credentials make any accidental real
# call fail authentication instead of succeeding against your account.
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")

VALID_ULID = "01J9Z3K8Q5V7X2M4N6P8R0T2W4"


def extraction_fields(**overrides: Any) -> dict[str, Any]:
    """A valid extraction as the model would return it, with optional changes."""
    return {
        "title": "Backend Engineer",
        "company": "Acme",
        "seniority": "mid",
        "employment_type": "full_time",
        "work_mode": "hybrid",
        "locations": ["New York, NY"],
        "min_years_experience": 3,
        "required_skills": ["Python", "AWS"],
        "preferred_skills": ["Terraform"],
        **overrides,
    }


@pytest.fixture(autouse=True)
def _clear_settings_cache() -> Iterator[None]:
    """Settings are cached per process; reset around each test."""
    from triage.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()
