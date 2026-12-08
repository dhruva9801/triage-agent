"""Domain models: what a posting is, independent of where it is stored."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator

from triage.core.ids import new_ulid
from triage.core.messages import ULID_PATTERN


class Source(StrEnum):
    MANUAL = "manual"
    GREENHOUSE = "greenhouse"


class Status(StrEnum):
    """Pipeline stages. ANALYZED and FAILED are terminal."""

    PENDING = "PENDING"
    FETCHED = "FETCHED"
    EXTRACTED = "EXTRACTED"
    ANALYZED = "ANALYZED"
    FAILED = "FAILED"


TERMINAL = frozenset({Status.ANALYZED, Status.FAILED})


class Seniority(StrEnum):
    INTERN = "intern"
    ENTRY = "entry"
    MID = "mid"
    SENIOR = "senior"
    LEAD = "lead"
    UNKNOWN = "unknown"


class EmploymentType(StrEnum):
    FULL_TIME = "full_time"
    PART_TIME = "part_time"
    CONTRACT = "contract"
    INTERNSHIP = "internship"
    UNKNOWN = "unknown"


class WorkMode(StrEnum):
    ONSITE = "onsite"
    HYBRID = "hybrid"
    REMOTE = "remote"
    UNKNOWN = "unknown"


# Limits the model can actually get wrong. They live in validators, not in the
# JSON schema: Bedrock's constrained decoding rejects minimum/maximum/maxLength.
MAX_YEARS = 30
MAX_ITEMS = 40
MAX_ITEM_CHARS = 60


def _clean(items: list[str]) -> list[str]:
    """Strip, drop blanks, and de-duplicate case-insensitively, keeping order."""
    seen: set[str] = set()
    out: list[str] = []
    for item in (i.strip() for i in items):
        if item and item.casefold() not in seen:
            seen.add(item.casefold())
            out.append(item)
    return out


class Extraction(BaseModel):
    """Structured requirements extracted from one job posting."""

    # extra="forbid" emits additionalProperties: false, which Bedrock requires
    # on every object. No field has a default, so every field is "required"
    # and the model must decide each one explicitly (null or "unknown").
    model_config = ConfigDict(extra="forbid", frozen=True)

    title: str
    company: str | None
    seniority: Seniority
    employment_type: EmploymentType
    work_mode: WorkMode
    locations: list[str]
    min_years_experience: int | None
    required_skills: list[str]
    preferred_skills: list[str]

    @field_validator("title")
    @classmethod
    def _title_present(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("must not be empty")
        return value.strip()

    @field_validator("min_years_experience")
    @classmethod
    def _plausible_years(cls, value: int | None) -> int | None:
        if value is not None and not 0 <= value <= MAX_YEARS:
            raise ValueError(f"must be between 0 and {MAX_YEARS}, or null")
        return value

    @field_validator("locations", "required_skills", "preferred_skills")
    @classmethod
    def _short_names(cls, items: list[str], info: ValidationInfo) -> list[str]:
        cleaned = _clean(items)
        if info.field_name == "preferred_skills":
            # A skill the posting requires is not also "nice to have".
            required = {s.casefold() for s in info.data.get("required_skills", [])}
            cleaned = [s for s in cleaned if s.casefold() not in required]
        sentences = [s for s in cleaned if len(s) > MAX_ITEM_CHARS]
        if sentences:
            raise ValueError(
                f"each item must be a short name (max {MAX_ITEM_CHARS} characters), "
                f"not a sentence: {sentences[:3]}"
            )
        if len(cleaned) > MAX_ITEMS:
            raise ValueError(f"at most {MAX_ITEMS} items")
        return cleaned


class Posting(BaseModel):
    model_config = ConfigDict(frozen=True)

    user_sub: str = Field(min_length=1, max_length=128)
    posting_id: str = Field(pattern=ULID_PATTERN)
    source: Source
    url: str | None = None
    status: Status = Status.PENDING
    attempt_count: int = 0
    last_error: str | None = None
    extraction: Extraction | None = None
    created_at: datetime
    updated_at: datetime

    @classmethod
    def new(cls, user_sub: str, source: Source, url: str | None = None) -> Posting:
        now = datetime.now(UTC)
        return cls(
            user_sub=user_sub,
            posting_id=new_ulid(),
            source=source,
            url=url,
            created_at=now,
            updated_at=now,
        )
