from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from scripts.collect_postings import (
    Boards,
    FetchError,
    Source,
    collect,
    html_to_text,
    parse_listings,
    parse_source,
    refresh,
)

# Same markup as the real list: an emoji marker, "↳" for "same company",
# a multi-location cell, and the employer's link before Simplify's.
README = """
## 💻 Software Engineering Internship Roles
<table><tbody>
<tr>
<td>🔥 <strong><a href="https://simplify.jobs/c/Acme">Acme</a></strong></td>
<td>Software Engineer Intern 🎓</td>
<td><details><summary><strong>2 locations</strong></summary>NYC<br>Austin, TX</details></td>
<td><a href="https://job-boards.greenhouse.io/acme/jobs/111?utm_source=Simplify">Apply</a>
<a href="https://simplify.jobs/p/1">Simplify</a></td>
<td>0d</td>
</tr>
<tr>
<td>↳</td>
<td>Backend Intern</td>
<td>NYC</td>
<td><a href="https://jobs.lever.co/acme/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/apply">Apply</a></td>
<td>1d</td>
</tr>
<tr>
<td><strong>Globex</strong></td>
<td>Platform Intern</td>
<td>Remote</td>
<td><a href="https://jobs.lever.co/globex/bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb">Apply</a></td>
<td>2d</td>
</tr>
<tr>
<td><strong>Umbrella</strong></td>
<td>Data Intern</td>
<td>Boston, MA</td>
<td><a href="https://umbrella.wd1.myworkdayjobs.com/jobs/123">Apply</a></td>
<td>2d</td>
</tr>
</tbody></table>

## 🤖 Data Science, AI & Machine Learning Internship Roles
<table><tbody>
<tr>
<td><strong>Initech</strong></td>
<td>ML Intern</td>
<td>SF</td>
<td><a href="https://jobs.ashbyhq.com/initech/cccccccc-cccc-cccc-cccc-cccccccccccc/application">Apply</a></td>
<td>3d</td>
</tr>
</tbody></table>

## 📈 Quantitative Finance Internship Roles
<table><tbody>
<tr>
<td><strong>Quantco</strong></td>
<td>Quant Intern</td>
<td>NYC</td>
<td><a href="https://job-boards.greenhouse.io/quantco/jobs/999">Apply</a></td>
<td>0d</td>
</tr>
</tbody></table>
"""

BODY = "We build things. " * 10

RESPONSES: dict[str, Any] = {
    "https://boards-api.greenhouse.io/v1/boards/acme/jobs/111": {
        "location": {"name": "New York, NY"},
        # Greenhouse escapes its HTML.
        "content": f"&lt;p&gt;{BODY}&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;",
    },
    "https://api.lever.co/v0/postings/acme/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa": {
        "workplaceType": "hybrid",
        "categories": {
            "location": "NYC",
            "allLocations": ["NYC", "Austin, TX"],
            "commitment": "Intern",
            "team": "Platform",
        },
        "descriptionPlain": BODY,
        "lists": [{"text": "Requirements", "content": "<li>Java</li><li>SQL</li>"}],
        "additionalPlain": "Equal opportunity employer.",
    },
    "https://api.ashbyhq.com/posting-api/job-board/initech": {
        "jobs": [
            {
                "id": "cccccccc-cccc-cccc-cccc-cccccccccccc",
                "location": "San Francisco",
                "secondaryLocations": [{"location": "Seattle"}],
                "workplaceType": "Hybrid",
                "isRemote": True,
                "employmentType": "Intern",
                "team": "Research",
                "descriptionPlain": BODY,
            }
        ]
    },
}


class FakeNetwork:
    """Serves `responses`; anything else behaves like a closed posting."""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.responses = RESPONSES if responses is None else responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> Any:
        self.calls.append(url)
        if url not in self.responses:
            raise FetchError(f"{url}: HTTP Error 404")
        return self.responses[url]


def test_listings_come_only_from_target_sections_with_clean_fields() -> None:
    listings = parse_listings(README)

    assert [(x.section, x.company, x.role) for x in listings] == [
        ("swe", "Acme", "Software Engineer Intern"),
        ("swe", "Acme", "Backend Intern"),  # "↳" inherits the company
        ("swe", "Globex", "Platform Intern"),
        ("swe", "Umbrella", "Data Intern"),
        ("ds", "Initech", "ML Intern"),
    ]
    assert listings[0].location == "NYC; Austin, TX"
    assert listings[0].url.startswith("https://job-boards.greenhouse.io/acme/jobs/111")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://job-boards.greenhouse.io/acme/jobs/111?x=1", Source("greenhouse", "acme", "111")),
        ("https://boards.greenhouse.io/acme/jobs/222", Source("greenhouse", "acme", "222")),
        (
            "https://jobs.lever.co/acme/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa/apply",
            Source("lever", "acme", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
        ),
        (
            "https://jobs.ashbyhq.com/initech/cccccccc-cccc-cccc-cccc-cccccccccccc/application",
            Source("ashby", "initech", "cccccccc-cccc-cccc-cccc-cccccccccccc"),
        ),
        ("https://umbrella.wd1.myworkdayjobs.com/jobs/123", None),
    ],
)
def test_only_boards_with_a_public_api_are_used(url: str, expected: Source | None) -> None:
    assert parse_source(url) == expected


def test_html_becomes_readable_text() -> None:
    markup = "<p>About&nbsp;us</p><ul><li>Python</li><li>SQL &amp; AWS</li></ul>"

    assert html_to_text(markup) == "About us\n\n- Python\n\n- SQL & AWS"


def test_collect_saves_text_manifest_and_blank_labels(tmp_path: Path) -> None:
    entries = collect(
        parse_listings(README), Boards(FakeNetwork(), 0), tmp_path, per_section=5, seed=1
    )

    # One posting per company; Globex is closed (404) and Umbrella is on Workday.
    assert sorted(e["company"] for e in entries) == ["Acme", "Initech"]
    for entry in entries:
        text = (tmp_path / "postings" / f"{entry['id']}.txt").read_text()
        assert text.startswith(f"{entry['role']}\n{entry['company']} | {entry['location']}\n")
        assert entry["sha256"] == hashlib.sha256(text.encode()).hexdigest()
        label = json.loads((tmp_path / "labels" / f"{entry['id']}.json").read_text())
        assert label["labeled"] is False
    manifest = (tmp_path / "postings.jsonl").read_text().splitlines()
    assert [json.loads(line)["id"] for line in manifest] == sorted(e["id"] for e in entries)


def test_greenhouse_html_is_unescaped_before_tags_are_stripped(tmp_path: Path) -> None:
    listings = [x for x in parse_listings(README) if x.role == "Software Engineer Intern"]

    [entry] = collect(listings, Boards(FakeNetwork(), 0), tmp_path, per_section=1, seed=1)

    text = (tmp_path / "postings" / f"{entry['id']}.txt").read_text()
    assert "- Python" in text
    assert "&lt;" not in text and "<p>" not in text


def test_a_rerun_keeps_your_labels_and_fetches_nothing_new(tmp_path: Path) -> None:
    listings = parse_listings(README)
    entries = collect(listings, Boards(FakeNetwork(), 0), tmp_path, per_section=5, seed=1)
    label = tmp_path / "labels" / f"{entries[0]['id']}.json"
    label.write_text('{"labeled": true}')
    network = FakeNetwork()

    again = collect(listings, Boards(network, 0), tmp_path, per_section=1, seed=1)

    assert again == entries
    assert label.read_text() == '{"labeled": true}'
    assert network.calls == []


def test_a_lost_manifest_never_costs_you_a_finished_label(tmp_path: Path) -> None:
    listings = parse_listings(README)
    entries = collect(listings, Boards(FakeNetwork(), 0), tmp_path, per_section=5, seed=1)
    label = tmp_path / "labels" / f"{entries[0]['id']}.json"
    label.write_text('{"labeled": true}')
    (tmp_path / "postings.jsonl").unlink()

    collect(listings, Boards(FakeNetwork(), 0), tmp_path, per_section=5, seed=1)

    assert label.read_text() == '{"labeled": true}'


@pytest.mark.parametrize(
    ("source", "details"),
    [
        (Source("greenhouse", "acme", "111"), "Location: New York, NY"),
        (
            Source("lever", "acme", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"),
            "Location: NYC; Austin, TX\nWorkplace: hybrid\nCommitment: Intern\nTeam: Platform",
        ),
        (
            Source("ashby", "initech", "cccccccc-cccc-cccc-cccc-cccccccccccc"),
            "Location: San Francisco; Seattle\nWorkplace: Hybrid\n"
            "Employment type: Intern\nTeam: Research",
        ),
    ],
)
def test_the_job_details_beside_a_posting_come_before_its_description(
    source: Source, details: str
) -> None:
    text = Boards(FakeNetwork(), 0).text(source)

    assert text.startswith(f"{details}\n\nWe build things.")


def test_unknown_details_are_left_out_not_printed() -> None:
    url = "https://api.lever.co/v0/postings/acme/aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    job = {**RESPONSES[url], "workplaceType": "unspecified", "categories": {"team": ""}}

    text = Boards(FakeNetwork({url: job}), 0).text(Source("lever", "acme", url[-36:]))

    assert text.startswith("We build things.")


def test_refresh_redownloads_the_same_set_and_keeps_closed_postings(tmp_path: Path) -> None:
    listings = parse_listings(README)
    old = json.loads(json.dumps(RESPONSES).replace("We build things.", "Old wording here."))
    before = collect(listings, Boards(FakeNetwork(old), 0), tmp_path, per_section=5, seed=1)
    label = tmp_path / "labels" / f"{before[0]['id']}.json"
    label.write_text('{"labeled": true}')
    open_now = {url: job for url, job in RESPONSES.items() if "ashbyhq" not in url}

    after = refresh(Boards(FakeNetwork(open_now), 0), tmp_path)  # Initech has closed

    assert [e["id"] for e in after] == [e["id"] for e in before]
    for entry in after:
        text = (tmp_path / "postings" / f"{entry['id']}.txt").read_text()
        wording = "Old wording here." if entry["board"] == "ashby" else "We build things."
        assert wording in text
        assert entry["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert label.read_text() == '{"labeled": true}'
