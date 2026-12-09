# Summer-Research-Dependency-Bots

Research code for studying how Dependabot and Renovate handle security vulnerabilities.

## `botsec`: find repos with CVE-fixing bot PRs

`botsec collect` finds GitHub repositories that use Dependabot, Renovate, or either, lists
their bot PRs, and counts the **security PRs**: PRs that update a package from a version
affected by a GitHub-reviewed advisory (GHAD) to a version that is not.

It keeps checking repositories until it has accepted the number you asked for, where
"accepted" means the repo has at least `--min-security` security PRs.

### Setup

```bash
pip install -r requirements.txt
```

You need a GitHub token, because the GraphQL API doesn't allow anonymous requests.
Create a fine-grained token on GitHub (Settings → Developer settings → Personal access
tokens). Read-only access to public repositories is enough. Copy `.env.example` to `.env`
and paste the token there. `.env` is git-ignored.

### Examples

20 repos that use Dependabot and have at least 3 Dependabot security PRs since 2024:

```bash
python -m botsec collect --bot dependabot --repos 20 --min-security 3
```

The same for Renovate, keeping only repos that don't also use Dependabot:

```bash
python -m botsec collect --bot renovate --repos 20 --min-security 3 --exclusive
```

Repos using either bot (security PRs from both bots are added together):

```bash
python -m botsec collect --bot either --repos 50 --min-security 5
```

Check specific repos instead of discovering them (useful for a pilot):

```bash
python -m botsec collect --bot either --repo expressjs/express --repo vitejs/vite
```

Or give a file of repos: a text file with one `owner/name` per line, or a CSV with a `name`
(or `repo`) column, such as `final_repos.csv` from the data-collection pipeline:

```bash
python -m botsec collect --bot either --since 2025-01-01 --until 2026-11-30 \
    --repos-file ../summer-research-data-collection/data/final_repos.csv
```

botsec counts PRs *opened* between `--since` and `--until`, in any state; filter `prs.csv` on
`pr_merged_at` if you only want merged PRs.

Run `python -m botsec collect --help` for all options: date range (`--since`, `--until`),
star threshold (`--min-stars`, default 10), forks and archived repos (skipped by default),
`--include-actions` (GitHub Actions updates are not counted by default, because they are
CI dependencies, not code dependencies), and `--require-cve` (only count advisories with a CVE ID).

### How it works

1. **Discover candidates.** Search for PRs by `app/dependabot` / `app/renovate` opened in
   the last `--discover-days` days, one day at a time, and collect the repositories they
   belong to. GitHub search returns at most 1,000 results per query, so this is a
   convenience sample of active repositories, not a random sample of GitHub.
2. **List each repo's bot PRs** opened between `--since` and `--until` (title, body,
   branch, labels, timestamps, changed files).
3. **Work out what each PR updates** (package, old version, new version, ecosystem):
   - Dependabot: the ecosystem comes from the branch (`dependabot/npm_and_yarn/...`) and the
     versions from "Bumps [x] from A to B" / "Updates `x` from A to B" lines.
   - Renovate: the versions come from the "Package | Change" table, and the ecosystem from
     Mend badge or renovatebot.com/diffs links, or from the changed files.
   - Text inside `<details>` blocks (copied release notes) is ignored.
4. **Advisory matching**, per (PR, advisory) pair. A pair counts when:
   1. the old version is affected by a GitHub-reviewed advisory,
   2. the new version is no longer affected by it,
   3. the advisory was published before the PR was opened,
   4. the advisory is not withdrawn.

   GitHub's own `GET /advisories?affects=package@version` decides whether a version is
   affected, so no version comparison is reimplemented here.
5. A **security PR** is a PR with at least one counted pair.

The bots' own security markers are recorded but **not** used for counting: Renovate's
`[SECURITY]` title suffix, and the Dependabot footer "You can disable automated security fix
PRs…". The footer is undocumented, and so far it has only been checked on a small sample.

### Output

Each run writes to `data/` (git-ignored). Timestamps are UTC.

| File | Contents |
|---|---|
| `data/derived/<run>/repos.csv` | One row per repo checked: accepted or not (and why), PR and security-PR counts per bot, bot config files found, stars |
| `data/derived/<run>/prs.csv` | One row per bot PR: timestamps, state, parsed updates, security marker, CVE/GHSA IDs mentioned in the body |
| `data/derived/<run>/security_pairs.csv` | One row per (PR, advisory) pair: package, versions, GHSA/CVE ID, severity, advisory published/reviewed dates, `counted` |
| `data/derived/<run>/run.json` | Arguments, start/finish time, status, number of API calls |
| `data/raw/<run>/prs.jsonl` | The PRs exactly as GitHub returned them, with fetch time |
| `data/cache.sqlite` | API cache shared across runs (each entry has a `fetched_at`), so re-runs are fast |

### Known limitations

- **Today's advisory database.** Advisories are looked up as they are now, not as they
  were when each PR was opened. Rebuilding the historical database from
  `github/advisory-database`'s Git history is still to do.
- **Versions come from PR text, not lockfiles.** Updates that only change a lockfile
  (transitive dependencies) are missed. Renovate range updates (`^1.2.3 → ^1.2.4`) use the
  range's lower bound, which may not be the installed version.
- **Removals aren't counted.** A PR that fixes a vulnerability by removing a dependency
  (e.g. "Removes `node-forge`") is not counted.
- **Opened to fix vs happened to fix.** Advisory matching also counts routine updates that
  happen to move past a fixed version (category B in the methodology). Use the
  `bot_security_marker` column to separate them.
- **Self-hosted Renovate** runs under other account names and isn't found.
- Ecosystems without GHAD advisories (Docker, Terraform, …) can't match. They are counted
  in the `*_prs_unmapped_ecosystem` columns.

### Tests

```bash
python -m unittest discover -s tests -t .
```

The parser tests use real Dependabot and Renovate PRs saved in `tests/fixtures/`.
