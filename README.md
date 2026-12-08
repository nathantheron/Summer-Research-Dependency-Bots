# JS/TS and Python projects using Dependabot or Renovate

## Setup
    python3 -m venv .venv && .venv/bin/pip install -r requirements.lock
    export GITHUB_TOKEN=...                       # public read access is enough
    gcloud auth application-default login         # Stage 1 only
    export GOOGLE_CLOUD_PROJECT=your-project-id   # Stage 1 only

## Run, 30 minutes in total
    caffeinate -i .venv/bin/python -m pipeline quick     # all stages; --minutes 30 is the default

Looks at a seeded random sample of the Stage 1 candidates and stops at the time limit.
Running it again continues the same random order, so the sample grows.

## Run, full census (days)
    .venv/bin/python -m pipeline stage1    # dry run, then asks before querying BigQuery
    .venv/bin/python -m pipeline stage2    # ... stage3, stage4, stage5, stage6
    .venv/bin/python -m pipeline status    # funnel, unresolved items
    .venv/bin/python -m pytest

State is kept in data/state.db; every stage can be interrupted and rerun. Runs, parameters
and the BigQuery job are logged in its `meta` table. Study parameters are in
pipeline/config.py. GitHub data changes over time, so archive data/state.db with the paper.

## Outputs (data/)
- final_repos.csv: selected repos, labels, per-bot PR counts by ecosystem
- bot_prs.csv: PRs of final repos (`ecosystem` = js / python / mixed / other;
  exclude `other` from analysis; `files_changed` is a JSON list of paths)
- dependabot_segments.csv: branch segment x file-based class, all classified Dependabot PRs
- recall_sample.csv, manual_check.csv

## Changes to the original design
- Language focus (requested): (JavaScript + TypeScript) or Python must be >= 90% of all
  language bytes. `language_share` is stored, so 95% can be applied afterwards. Applied in Stage 2.
- Repo `ecosystem` is js or python, from that codebase language; there is no `both`.
- `mixed` marks PRs touching both JS and Python dependency files; they count for criterion 5.
- `quick`: a random sample of candidates, not a census. Names GitHub reports as missing are
  not retried by id (reused names are); a check of 100 of them reports what this loses.
- `stage2 --sample N` (off by default) limits the study to N random candidates.

## Limitations
- Language bytes include CSS, HTML, Vue etc., so the 90% rule removes many web frontends.
- Weekly commits include commits made by the bots themselves.
- requirements/base.txt does not match `requirements*.txt` on basename.
- Only the hosted accounts dependabot[bot] / renovate[bot]; self-hosted Renovate is missed.
- PRs whose file list GitHub cannot return are `other` with a null files_changed; Stage 4 reports how many.
- Stage 2 looks up the repo name with the most events, then falls back to repo id.
