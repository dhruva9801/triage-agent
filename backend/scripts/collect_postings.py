"""Collect real job postings for the extraction eval set.

Reads the SimplifyJobs internship list and keeps postings hosted on Greenhouse,
Lever or Ashby: their public JSON APIs return the posting text directly, so
there is no HTML scraping to break. A seeded sample, one posting per company,
is saved as:

    eval/postings/<id>.txt   posting text (gitignored: it belongs to the employer)
    eval/postings.jsonl      where each posting came from, with a hash (committed)
    eval/labels/<id>.json    a blank label to fill in by hand (committed)

Each posting is saved as the job details a reader sees beside the description
on the board (location, workplace, employment type, team), then the description.

Run from backend/, on your own machine:
    uv run python scripts/collect_postings.py --per-section 13
    uv run python scripts/collect_postings.py --refresh    # re-download the saved set

Re-running is safe: postings already collected are kept, and a label file is
never overwritten once it exists.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import random
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, cast

README_URL = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/README.md"
# Section key -> words in the README heading. SWE first: it is the target role.
SECTIONS = {"swe": "Software Engineering", "ds": "Data Science"}
USER_AGENT = "triage-agent-eval-collector/1.0 (personal portfolio project)"
# Same bounds as POST /postings: shorter is not a posting, longer is rejected.
MIN_CHARS, MAX_CHARS = 50, 50_000

BOARD_URLS = {
    "greenhouse": re.compile(r"^https://(?:job-)?boards\.greenhouse\.io/([\w-]+)/jobs/(\d+)"),
    "lever": re.compile(r"^https://jobs\.lever\.co/([\w.-]+)/([0-9a-f-]{36})"),
    "ashby": re.compile(r"^https://jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})"),
}

# The blank label. "labeled": false keeps an unfinished label out of the eval.
LABEL_TEMPLATE: dict[str, Any] = {
    "labeled": False,
    "notes": "",
    "extraction": {
        "title": "",
        "company": None,
        "seniority": "unknown",
        "employment_type": "unknown",
        "work_mode": "unknown",
        "locations": [],
        "min_years_experience": None,
        "required_skills": [],
        "preferred_skills": [],
    },
}


class FetchError(Exception):
    """The posting could not be fetched (closed, moved, or the board is down)."""


FetchJson = Callable[[str], Any]


@dataclass(frozen=True)
class Listing:
    section: str
    company: str
    role: str
    location: str
    url: str


@dataclass(frozen=True)
class Source:
    board: str
    org: str
    job_id: str

    @property
    def posting_id(self) -> str:
        return re.sub(r"[^a-z0-9-]+", "-", f"{self.board}-{self.org}-{self.job_id}".lower())


# ---- parsing --------------------------------------------------------------------


class _Text(HTMLParser):
    """HTML to readable plain text: block tags become line breaks, <li> a bullet."""

    BLOCKS = frozenset({"p", "div", "br", "ul", "ol", "tr", "h1", "h2", "h3", "h4", "h5", "h6"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.BLOCKS or tag == "li":
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _Text()
    parser.feed(markup)
    lines = (re.sub(r"[ \t\xa0]+", " ", line).strip() for line in "".join(parser.parts).split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


class _Rows(HTMLParser):
    """Table rows as lists of cells; each cell is (text, links).

    A cell with several locations is "<summary>3 locations</summary>A<br>B<br>C":
    the summary is skipped and each <br> becomes "; ".
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[tuple[str, list[str]]]] = []
        self._in_summary = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.rows.append([])
        elif tag == "td" and self.rows:
            self.rows[-1].append(("", []))
        elif tag == "summary":
            self._in_summary = True
        elif tag == "br":
            self.handle_data("; ")
        elif tag == "a" and self.rows and self.rows[-1]:
            href = dict(attrs).get("href")
            if href:
                self.rows[-1][-1][1].append(href)

    def handle_endtag(self, tag: str) -> None:
        if tag == "summary":
            self._in_summary = False

    def handle_data(self, data: str) -> None:
        if self.rows and self.rows[-1] and not self._in_summary:
            text, links = self.rows[-1][-1]
            self.rows[-1][-1] = (text + data, links)


def _plain(text: str) -> str:
    """Drop emoji and markers such as 🔥 or 🎓; keep letters in any language."""
    kept = "".join(c for c in text if c.isascii() or c.isalpha())
    return re.sub(r"\s+", " ", kept).strip()


def parse_listings(readme: str) -> list[Listing]:
    listings: list[Listing] = []
    for chunk in re.split(r"^## ", readme, flags=re.MULTILINE)[1:]:
        heading = chunk.splitlines()[0]
        section = next((key for key, words in SECTIONS.items() if words in heading), None)
        if section is None:
            continue
        parser = _Rows()
        parser.feed(chunk)
        company = ""
        for cells in parser.rows:
            if len(cells) < 4 or not cells[3][1]:
                continue  # header row, or no application link
            name = _plain(cells[0][0])
            company = name or company  # "↳" means "same company as the row above"
            listings.append(
                Listing(section, company, _plain(cells[1][0]), _plain(cells[2][0]), cells[3][1][0])
            )
    return listings


def parse_source(url: str) -> Source | None:
    for board, pattern in BOARD_URLS.items():
        if match := pattern.match(url):
            return Source(board, match.group(1), match.group(2))
    return None


# ---- fetching -------------------------------------------------------------------


def fetch_json(url: str) -> Any:
    # S310: every URL is built in Boards from a fixed https:// prefix.
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310
            return json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise FetchError(f"{url}: {exc}") from exc


def _shown(value: Any) -> bool:
    """A detail worth printing: boards fill unknown fields with "" or "unspecified"."""
    return bool(value) and str(value).strip().lower() not in {"", "unspecified", "none"}


class Boards:
    """Fetches posting text. Ashby only serves whole boards, so each is fetched once."""

    def __init__(self, fetch: FetchJson, pause_seconds: float = 0.5) -> None:
        self._fetch = fetch
        self._pause = pause_seconds
        self._ashby: dict[str, Any] = {}

    def text(self, source: Source) -> str:
        """The job details shown beside the posting, then its description."""
        details, body = self._posting(source)
        lines = [f"{name}: {value}" for name, value in details.items() if _shown(value)]
        return "\n".join([*lines, "", body]).strip() if lines else body

    def _posting(self, source: Source) -> tuple[dict[str, Any], str]:
        if source.board == "greenhouse":
            job = self._get(
                f"https://boards-api.greenhouse.io/v1/boards/{source.org}/jobs/{source.job_id}"
            )
            details = {"Location": job.get("location", {}).get("name")}
            # Greenhouse sends the HTML entity-escaped: &lt;p&gt; rather than <p>.
            return details, html_to_text(html.unescape(str(job["content"])))
        if source.board == "lever":
            job = self._get(f"https://api.lever.co/v0/postings/{source.org}/{source.job_id}")
            categories = job.get("categories", {})
            details = {
                "Location": "; ".join(categories.get("allLocations") or [])
                or categories.get("location"),
                "Workplace": job.get("workplaceType"),
                "Commitment": categories.get("commitment"),
                "Team": categories.get("team"),
            }
            parts = [str(job.get("descriptionPlain", ""))]
            for item in job.get("lists", []):
                parts.append(f"{item['text']}\n{html_to_text(str(item['content']))}")
            parts.append(str(job.get("additionalPlain", "")))
            return details, "\n\n".join(part.strip() for part in parts if part.strip())
        if source.org not in self._ashby:
            self._ashby[source.org] = self._get(
                f"https://api.ashbyhq.com/posting-api/job-board/{source.org}"
            )
        for job in self._ashby[source.org].get("jobs", []):
            if job.get("id") == source.job_id:
                others: list[str] = []
                for extra in cast(list[Any], job.get("secondaryLocations") or []):
                    place = (
                        cast(dict[str, Any], extra).get("location")
                        if isinstance(extra, dict)
                        else extra
                    )
                    others.append(str(place))
                details = {
                    "Location": "; ".join([str(job.get("location") or ""), *others]).strip("; "),
                    "Workplace": job.get("workplaceType")
                    or ("Remote" if job.get("isRemote") else None),
                    "Employment type": job.get("employmentType"),
                    "Team": job.get("team"),
                }
                return details, str(job.get("descriptionPlain", "")).strip()
        raise FetchError(f"ashby {source.org}/{source.job_id}: no longer listed")

    def _get(self, url: str) -> Any:
        time.sleep(self._pause)  # be polite to public endpoints
        return self._fetch(url)


# ---- collecting -----------------------------------------------------------------


def collect(
    listings: list[Listing], boards: Boards, out: Path, per_section: int, seed: int
) -> list[dict[str, Any]]:
    """Save up to `per_section` postings per section, one per company.

    Returns the full manifest (earlier runs included), sorted by ID.
    """
    manifest_path = out / "postings.jsonl"
    manifest: dict[str, dict[str, Any]] = {}
    if manifest_path.exists():
        for line in manifest_path.read_text().splitlines():
            entry = json.loads(line)
            manifest[entry["id"]] = entry
    (out / "postings").mkdir(parents=True, exist_ok=True)
    (out / "labels").mkdir(parents=True, exist_ok=True)

    companies = {entry["company"] for entry in manifest.values()}
    rng = random.Random(seed)  # noqa: S311 - sampling, not security
    for section in SECTIONS:
        have = sum(1 for entry in manifest.values() if entry["section"] == section)
        candidates = [
            (lst, src)
            for lst in listings
            if lst.section == section and (src := parse_source(lst.url))
        ]
        rng.shuffle(candidates)
        for listing, source in candidates:
            if have >= per_section:
                break
            if source.posting_id in manifest or listing.company in companies:
                continue
            try:
                body = boards.text(source)
            except FetchError as exc:
                print(f"skip {source.posting_id}: {exc}")
                continue
            text = _compose(listing, body)
            if not MIN_CHARS <= len(text) <= MAX_CHARS:
                print(f"skip {source.posting_id}: {len(text)} characters")
                continue
            (out / "postings" / f"{source.posting_id}.txt").write_text(text)
            label = out / "labels" / f"{source.posting_id}.json"
            if not label.exists():
                label.write_text(json.dumps(LABEL_TEMPLATE, indent=2) + "\n")
            manifest[source.posting_id] = _entry(source, listing, text)
            companies.add(listing.company)
            have += 1
            print(f"saved {source.posting_id}: {listing.company}, {listing.role}")

    entries = [manifest[key] for key in sorted(manifest)]
    manifest_path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))
    return entries


def _compose(listing: Listing, body: str) -> str:
    return f"{listing.role}\n{listing.company} | {listing.location}\n\n{body}\n"


def _entry(source: Source, listing: Listing, text: str) -> dict[str, Any]:
    return {
        "id": source.posting_id,
        **asdict(listing),
        "board": source.board,
        "chars": len(text),
        "sha256": hashlib.sha256(text.encode()).hexdigest(),
    }


def refresh(boards: Boards, out: Path) -> list[dict[str, Any]]:
    """Re-download every posting already in the manifest; same set, same labels.

    A posting that has closed since keeps its saved text: the label was written
    against it, and the hash still matches.
    """
    manifest_path = out / "postings.jsonl"
    entries = [json.loads(line) for line in manifest_path.read_text().splitlines()]
    fields = ("section", "company", "role", "location", "url")
    updated: list[dict[str, Any]] = []
    for entry in entries:
        listing = Listing(**{name: entry[name] for name in fields})
        source = parse_source(listing.url)
        try:
            if source is None:
                raise FetchError(f"unsupported URL {listing.url}")
            text = _compose(listing, boards.text(source))
        except FetchError as exc:
            print(f"kept {entry['id']} as saved: {exc}")
            updated.append(entry)
            continue
        (out / "postings" / f"{entry['id']}.txt").write_text(text)
        updated.append(_entry(source, listing, text))
        print(f"refreshed {entry['id']}")
    manifest_path.write_text("".join(json.dumps(entry) + "\n" for entry in updated))
    return updated


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--per-section", type=int, default=13, help="postings per section")
    parser.add_argument(
        "--seed", type=int, default=2027, help="sample seed (same seed, same picks)"
    )
    parser.add_argument("--readme", type=Path, help="local copy of the list instead of GitHub")
    parser.add_argument("--out", type=Path, default=Path("eval"))
    parser.add_argument(
        "--refresh", action="store_true", help="re-download the saved postings, keep the set"
    )
    args = parser.parse_args()

    if args.refresh:
        entries = refresh(Boards(fetch_json), args.out)
        print(f"{len(entries)} postings in {args.out / 'postings.jsonl'}")
        return

    if args.readme:
        readme = args.readme.read_text()
    else:
        request = urllib.request.Request(README_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - fixed https URL
            readme = response.read().decode()

    listings = parse_listings(readme)
    usable = sum(1 for listing in listings if parse_source(listing.url))
    print(f"{len(listings)} open listings, {usable} on Greenhouse, Lever or Ashby")
    entries = collect(listings, Boards(fetch_json), args.out, args.per_section, args.seed)
    print(f"{len(entries)} postings in {args.out / 'postings.jsonl'}")


if __name__ == "__main__":
    main()
