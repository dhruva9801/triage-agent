# Extraction eval set

Real job postings with hand-written labels: the ground truth the extractor is
measured against.

    postings.jsonl      where each posting came from, with a hash (committed)
    postings/<id>.txt   the posting text (gitignored: it belongs to the employer)
    labels/<id>.json    your label (committed)

## Collect

From backend/:

    uv run python scripts/collect_postings.py --per-section 13

Same seed, same picks. Re-running keeps what you have and never overwrites a label.
To re-download the postings you already have (same set, labels untouched):

    uv run python scripts/collect_postings.py --refresh

## Label

Open a posting and its label side by side. Fill in `extraction` from the
posting file alone, then set `"labeled": true`. Do not look the job up online:
the model only sees this file, so the label must too. Do not run the model first: a
pre-filled answer anchors you, and the score stops meaning anything.

Follow the same rules as the extractor's prompt (src/triage/extractor.py), so
the eval measures whether the model follows the spec:

- Only what the posting states. Not stated: null, [] or "unknown".
- The detail lines at the top (Location, Workplace, Commitment, Employment
  type, Team) come from the job board and are part of the posting. Use them.
- title: as written. company: the employer, or null.
- seniority: intern, entry, mid, senior, lead or unknown.
- employment_type: full_time, part_time, contract, internship or unknown.
- work_mode: onsite, hybrid, remote or unknown.
- locations: as written; [] if none.
- min_years_experience: the smallest number of years asked for; null if none.
- required_skills: "required", "must have", minimum qualifications, or listed
  with no qualifier.
- preferred_skills: "preferred", "nice to have", "bonus", "a plus".
- Skills as short resume names: "Python", "AWS Lambda", "CI/CD". Split
  "Python/Java" into two.
- "X or Y" (either one will do): put both in required_skills and say so in
  `notes`.
- No soft skills (communication, teamwork) and no degrees: they are not skills
  you can compare against a resume.

`notes` is for you, not the score: write why you chose an answer whenever it was
a judgment call. When the model disagrees with a label, the note tells you
whether the model or the label was wrong.
