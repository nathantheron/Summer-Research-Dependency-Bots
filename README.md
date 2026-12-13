# Summer-Research-Dependency-Bots

Research code for studying how Dependabot and Renovate handle security vulnerabilities in
JS/TS and Python projects.

## Workflow

One pipeline (`pipeline/`), then the analysis (`analysis/`):

| Step | Command | What it does | Tools |
|---|---|---|---|
| Stage 1 | `stage1` | Every repo with a PR by `dependabot[bot]` / `renovate[bot]`, Jan 2024 – Nov 2026 | GH Archive on BigQuery |
| Stage 2 | `stage2` | Not a fork, not archived, ≥ 10 stars, created before 2024-01-01, last commit on the default branch on/after 2026-06-01, JS/TS or Python ≥ 90% of code | GitHub GraphQL |
| Stage 3 | `stage3` | Median ≥ 1 commit per week over the window (152 full weeks, 2024-01-01 – 2026-11-29), ≥ 100 commits on the default branch | GitHub GraphQL + REST |
| Stage 4 | `stage4` | Downloads the bot PRs (text, state, dates, changed files); keeps repos with ≥ 10 bot PRs → `final_repos.csv`, `bot_prs.csv` | GitHub GraphQL + REST |
| Stage 5 | `stage5` | Recall check: how many independently sampled bot repos Stage 1 found | GitHub search |
| Stage 6 | `stage6` | Random sample of final repos for manual checking | – |
| Security | `security` | Which bot PRs fix a known vulnerability → `security_pairs.csv` and the security columns of `bot_prs.csv` | GitHub Advisory Database (local snapshot of `github/advisory-database`) |
| Analysis | `analysis/time_to_close.py` | Time to close / merge by severity, per repo and pooled | pandas, SciPy, matplotlib |

```bash
caffeinate -i python -m pipeline quick    # stages 1-6 on a random sample, 30 minutes
python -m pipeline security
python analysis/time_to_close.py          # or open analysis/time_to_close.ipynb
```

**PR definition (used everywhere):** a bot PR counts if it was **opened** between
2024-01-01 and 2026-11-30 (UTC), in **any state**: open, closed without merging, or merged.

**Activity (Stage 3):** the median number of commits per week on the default branch, over the
152 full weeks from Monday 2024-01-01 to Sunday 2026-11-29 (the window's last day, 2026-11-30,
is not a week of its own), must be at least 1. Weekly counts come from GraphQL
(`history(since:, until:) { totalCount }`, 1-2 queries per repo). GitHub's own last-52-weeks
statistics are still stored (`median_weekly_commits_last_52w`) for reference, not as a criterion.

**Data folders:** each study window has its own folder. `data-2024-2026/` (the default, set by
`DATA_FOLDER` in `pipeline/config.py`) holds this window; `data/` holds the earlier
2025-01-01 – 2026-11-30 collection. A `state.db` remembers its window and the pipeline refuses to
run on one collected for another window. To look at another folder, e.g.
`PIPELINE_DATA=data python -m pipeline status`. To work on the 2025–2026 collection, check out
the commit that collected it. The advisory snapshot (`data/advisory-database/`) is shared by all
folders.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
gcloud auth application-default login         # Stage 1 only
export GOOGLE_CLOUD_PROJECT=your-project-id   # Stage 1 only
```

You need a GitHub token, because the GraphQL API doesn't allow anonymous requests.
Create a fine-grained token on GitHub (Settings → Developer settings → Personal access
tokens). Read-only access to public repositories is enough. Copy `.env.example` to `.env`
and paste the token there (`GITHUB_TOKEN=...`; `export GITHUB_TOKEN=...` also works).
`.env` is git-ignored. Run commands from the repo root.

`requirements.lock` holds the exact package versions used for the December 2026 Stage 1 run.

## Running

### Quick run, 30 minutes
    caffeinate -i python -m pipeline quick     # all stages; --minutes 30 is the default

Looks at a seeded random sample of the Stage 1 candidates and stops at the time limit.
Running it again continues the same random order, so the sample grows.

### Per-bot samples (N repos per bot)
    caffeinate -i python -m pipeline quick --per-bot 500 --minutes 60

Renovate is only ~7% of the Stage 1 candidates, so a uniform sample needs ~3× the lookups to
reach N Renovate repos. With `--per-bot N`, each bot's candidates are drawn in their own random
order (the quick-mode shuffle, filtered to that bot) until `dependabot_only` and
`renovate_only` both have N final repos. Each group is a simple random sample of that bot's
candidates; repos from earlier quick runs are the start of both orders and stay in. Once used,
keep passing `--per-bot` (uniform quick runs are refused). `final_repos.csv` gains `in_sample`
and `sample_position`; the first N in-sample repos of a group by `sample_position` are a random
N. The security step checks sampled repos first, alternating between the bots.

`quick --per-bot` exits with status 75 while a group is short, so this loop grows the sample
and refreshes the security results every hour until both groups are full:

    caffeinate -i sh -c 'while true; do python -m pipeline quick --per-bot 500 --minutes 60; code=$?;
        python -m pipeline security || exit 1; [ $code -eq 75 ] || break; done'

### Snapshots (name a set of results)
    python -m pipeline snapshot 25x25    # copies the newest three CSVs to <data folder>/snapshots/25x25/

Runs no longer overwrite each other (see Outputs), so a snapshot only gives a result set a name.
Set `SNAPSHOT = "25x25"` in the notebook to read it.

### Full census (days)
    python -m pipeline stage1    # dry run, then asks before querying BigQuery
    python -m pipeline stage2    # ... stage3, stage4, stage5, stage6
    python -m pipeline status    # funnel, unresolved items

### Security step
    python -m pipeline security                     # after quick or stage4
    python -m pipeline security --require-cve       # only advisories with a CVE ID
    python -m pipeline security --include-actions   # also count GitHub Actions updates

Uses the PRs Stage 4 saved and a local snapshot of the GitHub Advisory Database, so it makes
no API calls and takes about a minute for all repos. Rerun it whenever Stage 4 adds repos; it
recomputes every repo, so all results come from the same snapshot.

The snapshot is a shallow clone of `github/advisory-database` (only
`advisories/github-reviewed`) in `data/advisory-database/`, made on the first run and never
updated automatically. Its commit is printed and stored with each run (`meta`,
`security:<time>`) — cite it in the paper. To move to a newer snapshot:
`git -C data/advisory-database pull`, then rerun `security`.

State is kept in `<data folder>/state.db`; every stage can be interrupted and rerun. If you change a
criterion in `config.py`, the next `quick` or `stage2` run re-applies it to repos already looked
up (`criteria recheck: ...`). Runs,
parameters and the BigQuery job are logged in its `meta` table. Study parameters are in
`pipeline/config.py`. GitHub data changes over time, so archive `state.db` with the paper.

## Outputs (`data-2024-2026/`, or the folder in `PIPELINE_DATA`; git-ignored; timestamps UTC)

Every command that writes CSVs (`quick`, `stage4`, `stage5`, `stage6`, `security`) writes them
to a new folder, `runs/<UTC time>_<command>/` in the data folder, with `run.json` (command and
arguments) and `run.log` (everything it printed). No run overwrites another run's files. `state.db` is
shared by all runs (it is the cache and the resume point). The notebook reads the newest
`*_security` folder unless you set `RUN`.

| File | Contents |
|---|---|
| `final_repos.csv` | Selected repos: bot label (`dependabot_only` / `renovate_only` / `both`), language, stars, median weekly commits over the window (`median_weekly_commits`) and over GitHub's last 52 weeks (`median_weekly_commits_last_52w`, reference only), bot PR counts by ecosystem |
| `bot_prs.csv` | One row per bot PR of a final repo: state, dates, URL, title, branches, labels, `ecosystem` (js / python / mixed / other; exclude `other`), changed files; after the security step also `is_security_pr`, parsed updates, bot security marker, CVE/GHSA IDs in the body |
| `security_pairs.csv` | One row per (PR, advisory) pair: package, versions, GHSA/CVE ID, severity, advisory dates, `counted` |
| `dependabot_segments.csv` | Dependabot branch segment × file-based class |
| `recall_sample.csv`, `manual_check.csv` | Stage 5 recall sample, Stage 6 manual check |
| `state.db` | Everything above plus PR bodies; `advisories` holds REST answers from before the local snapshot (no longer used) |
| `advisory-database/` | The pinned advisory snapshot (Git clone) and its index |
| `analysis/` | Tables written by `analysis/time_to_close.py` |

## How the security step works

1. **Work out what each PR updates** (package, old version, new version, ecosystem):
   - Dependabot: the ecosystem comes from the branch (`dependabot/npm_and_yarn/...`) and the
     versions from "Bumps [x] from A to B" / "Updates `x` from A to B" lines.
   - Renovate: the versions come from the "Package | Change" table, and the ecosystem from
     Mend badge or renovatebot.com/diffs links, or from the changed files.
   - Text inside `<details>` blocks (copied release notes) is ignored.
2. **Advisory matching**, per (PR, advisory) pair. A pair counts when:
   1. the old version is affected by a GitHub-reviewed advisory,
   2. the new version is no longer affected by it,
   3. the advisory was published before the PR was opened,
   4. the advisory is not withdrawn.

   Advisories come from a pinned local snapshot of the GitHub Advisory Database
   (`pipeline/advisory_db.py`). A version is affected if it lies in one of the advisory's
   ranges (introduced → fixed / last affected) and within the range GitHub displays, compared
   with the ecosystem's own version rules (`pipeline/versions.py`: PEP 440 for pip, SemVer
   for npm, …). Package names compare as the registry does (PEP 503 for pip).

   Checked against GitHub's own `GET /advisories?affects=package@version` answers: 43,405 of
   43,430 cached lookups agreed, and on 95,839 bot PRs the security label differed for 5
   (Renovate; non-release versions such as `21.0.0-next` and `14.x`, which GitHub reads
   loosely). The local snapshot also finds pip advisories filed under another spelling
   (`jupyter_server` for `jupyter-server`) that the REST lookup missed.
3. A **security PR** is a PR with at least one counted pair.

The bots' own security markers are recorded but **not** used for counting: Renovate's
`[SECURITY]` title suffix, and the Dependabot footer "You can disable automated security fix
PRs…". The footer is undocumented, and so far it has only been checked on a small sample.

## Changes to the original design
- PR definition: opened in the window, any state (see above). Stage 4 originally kept merged
  PRs only, windowed by merge date, without PR text; a state.db from then keeps those rows
  as `bot_prs_merged_only` / `scans_merged_only` and Stage 4 runs again.
- Language focus (requested): (JavaScript + TypeScript) or Python must be >= 90% of all
  language bytes. `language_share` is stored, so 95% can be applied afterwards. Applied in Stage 2.
- Repo `ecosystem` is js or python, from that codebase language; there is no `both`.
- `mixed` marks PRs touching both JS and Python dependency files; they count for criterion 5.
- `quick`: a random sample of candidates, not a census. Names GitHub reports as missing are
  not retried by id (reused names are); a check of 100 of them reports what this loses.
- `stage2 --sample N` (off by default) limits the study to N random candidates.

## Limitations

Repo selection:
- Language bytes include CSS, HTML, Vue etc., so the 90% rule removes many web frontends.
- Weekly commits include commits made by the bots themselves.
- requirements/base.txt does not match `requirements*.txt` on basename.
- Only the hosted accounts dependabot[bot] / renovate[bot]; self-hosted Renovate is missed.
- PRs whose file list GitHub cannot return are `other` with a null files_changed; Stage 4 reports how many.
- Stage 2 looks up the repo name with the most events, then falls back to repo id.

Security matching:
- **One advisory snapshot, not history.** Advisories are matched as they are in the pinned
  snapshot, not as they were when each PR was opened. Rebuilding the database at each PR's
  date from `github/advisory-database`'s Git history is still to do.
- **Versions come from PR text, not lockfiles.** Updates that only change a lockfile
  (transitive dependencies) are missed. Renovate range updates (`^1.2.3 → ^1.2.4`) use the
  range's lower bound, which may not be the installed version.
- **Removals aren't counted.** A PR that fixes a vulnerability by removing a dependency
  (e.g. "Removes `node-forge`") is not counted.
- **Opened to fix vs happened to fix.** Advisory matching also counts routine updates that
  happen to move past a fixed version (category B in the methodology). Use the
  `bot_security_marker` column to separate them.
- Ecosystems without GHAD advisories (Docker, Terraform, …) can't match; see
  `unmapped_ecosystem` in `bot_prs.csv`.

## Tests

```bash
python -m pytest tests
```

The parser tests use real Dependabot and Renovate PRs saved in `tests/fixtures/`.
