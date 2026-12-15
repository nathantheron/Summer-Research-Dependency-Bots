"""Stage 4: bot PRs opened in the window (any state), changed files, criterion 5, outputs.

What this stage does
--------------------
For every repo that has passed everything so far (Stage 2's verdict, plus Stage 3's normal
commits, total commits and human contributors, see PASSES below), it:

1. Lists all pull requests opened during the study window and keeps those opened by
   Dependabot or Renovate, whatever happened to them afterwards (open, closed or merged).
2. Gets the list of files each bot PR changed, and classifies the PR by the dependency
   files it touched: 'js' (package.json, lock files, ...), 'python' (requirements*.txt,
   pyproject.toml, ...), 'mixed' (both), or 'other' (neither). See classify.classify_pr.
3. Applies criterion 5: a repo needs at least MIN_BOT_PRS *merged* PRs from one bot that
   touch Python dependency files (class 'python' or 'mixed'). Open, closed-unmerged and
   non-Python PRs are still downloaded and exported, but do not count.
   The repo is labelled 'dependabot_only', 'renovate_only' or 'both' (classify.criterion5).
4. Writes the CSV outputs (see `export`).

Input:  `repos` (Stage 2) and `commits` (Stage 3).
Output: the `bot_prs` table (one row per bot PR), the `scans` table (one row per repo:
        'ok' if all its PRs were read, 'error' if not), and these CSV files:
            final_repos.csv           repos that meet every criterion
            bot_prs.csv               the bot PRs of those repos
            security_pairs.csv        (PR, security advisory) pairs, from the security step
            dependabot_segments.csv   check of the file-based class against Dependabot's
                                      branch names

`export` is also used on its own by other commands, to rewrite the CSVs from the database.
"""
import csv
import json
from collections import Counter

from . import config as C
from .classify import bot_of, classify_pr, criterion5, dependabot_segment, in_window
from .db import now
from .github import GraphQLError, pmap
from .sampling import annotate
from .stage3 import CONTRIBUTORS_TODO, WEEKS_TODO
from . import contributors as K_contrib

# GraphQL query: one page of a repo's pull requests, newest first. `cursor` says where the
# previous page ended (None for the first page); `n` is the page size.
LIST = """query($id: ID!, $cursor: String, $n: Int!) { node(id: $id) { ... on Repository {
  databaseId
  pullRequests(first: $n, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
    pageInfo { hasNextPage endCursor }
    nodes { id number title state createdAt mergedAt closedAt url headRefName baseRefName
            body labels(first: 20) { nodes { name } }
            author { __typename login } } } } } }"""

# GraphQL query: the first 100 changed files of several PRs at once.
FILES = """query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest {
  id files(first: 100) { pageInfo { hasNextPage endCursor } nodes { path } } } } }"""

# GraphQL query: the next 100 changed files of one PR (for PRs changing more than 100 files).
MORE = """query($id: ID!, $cursor: String) { node(id: $id) { ... on PullRequest {
  files(first: 100, after: $cursor) { pageInfo { hasNextPage endCursor } nodes { path } } } } }"""


class Skip(Exception):
    """This repo cannot be read now; left unscanned and reported."""


def page(gh, node_id, cursor):
    """One page of a repo's PRs. PRs with long descriptions can make a page of 100 too big
    for GitHub, so on failure the page size is halved (100, 50, 25, 12, 6). If even a page
    of 6 fails, the repo is skipped for this run."""
    n = C.PR_PAGE
    while True:
        try:
            data, _ = gh.graphql(LIST, {"id": node_id, "cursor": cursor, "n": n})
            break
        except GraphQLError as e:
            if n <= 10:
                raise Skip(str(e))
            n //= 2
    if not data.get("node") or data["node"].get("pullRequests") is None:
        raise Skip("repository not readable")
    return data["node"]["pullRequests"]


def list_prs(gh, node_id):
    """All PRs created since C.START, newest first, in any state (open, closed, merged).
    createdAt never changes, so the order is stable and stopping at the first older page
    is safe; PRs opened during the scan are after the window and not needed.

    Returns {PR number: PR}. It may include a few PRs from just before START (the last page
    read) and from after the window; bot_prs filters those out."""
    out, cursor = {}, None
    while True:
        p = page(gh, node_id, cursor)
        nodes = [n for n in p["nodes"] if n]          # GitHub can return null entries
        for n in nodes:
            out[n["number"]] = n
        # Stop at the last page, or once the oldest PR on this page is older than the window.
        if not p["pageInfo"]["hasNextPage"] or (nodes and nodes[-1]["createdAt"] < C.START):
            return out
        cursor = p["pageInfo"]["endCursor"]


def bot_prs(gh, node_id):
    """(bot, PR) for bot PRs opened in [START, END_EXCLUSIVE), any state.
    bot is 'dependabot' or 'renovate' (see classify.bot_of)."""
    return [(bot_of(p["author"]), p) for p in list_prs(gh, node_id).values()
            if bot_of(p["author"]) and in_window(p["createdAt"])]


def files_for(gh, repo_name, prs):
    """{node id: list of paths, or None if GitHub cannot provide them}.

    Tries GraphQL first, FILES_BATCH PRs per request. A batch that fails is split in half
    until the failing PR is found. Any PR whose files GraphQL could not give in full is
    then tried once more through the REST API (rest_files)."""
    ids = [p["id"] for p in prs]
    number = {p["id"]: p["number"] for p in prs}      # REST needs the PR number, not the id
    out = {}

    def fetch(chunk):
        """Files of the PRs in `chunk` (a list of PR ids), saved into `out`."""
        try:
            data, _ = gh.graphql(FILES, {"ids": chunk})
        except GraphQLError:
            if len(chunk) > 1:
                fetch(chunk[:len(chunk) // 2])
                fetch(chunk[len(chunk) // 2:])
            return                       # a single failing PR falls through to REST
        for n in data["nodes"]:
            if n and n.get("files"):
                f = n["files"]
                paths = [x["path"] for x in f["nodes"]]
                # More than 100 files: keep asking for the next 100 until there are no more.
                while f["pageInfo"]["hasNextPage"]:
                    try:
                        d, _ = gh.graphql(MORE, {"id": n["id"],
                                                 "cursor": f["pageInfo"]["endCursor"]})
                        f = (d.get("node") or {}).get("files")
                    except GraphQLError:
                        f = None
                    if not f:
                        paths = None      # incomplete: use REST instead
                        break
                    paths += [x["path"] for x in f["nodes"]]
                if paths is not None:
                    out[n["id"]] = paths

    for i in range(0, len(ids), C.FILES_BATCH):
        fetch(ids[i:i + C.FILES_BATCH])
    for i in ids:
        if i not in out:
            out[i] = rest_files(gh, repo_name, number[i])
    return out


def rest_files(gh, repo_name, number):
    """Changed files of one PR through the REST API, 100 per page. GitHub serves at most
    3000 files (30 pages) this way. Returns None if any page fails."""
    paths = []
    for p in range(1, 31):
        r = gh.rest("/repos/%s/pulls/%d/files" % (repo_name, number), per_page=100, page=p)
        if r.status_code != 200:
            return None
        paths += [f["filename"] for f in r.json()]
        if len(r.json()) < 100:          # a page that is not full is the last one
            break
    return paths


def scan(gh, repo):
    """Network only: (repo, [(bot, pr)], {pr id: paths}, error).

    Everything Stage 4 needs from GitHub for one repo. It does not write to the database:
    the caller does (see github.pmap for why)."""
    try:
        found = bot_prs(gh, repo["node_id"])
        # Merged PRs per bot, e.g. {'dependabot': 37}
        merged = Counter(b for b, p in found if p["state"] == "MERGED")
        files = {}
        # Fewer than MIN_BOT_PRS merged PRs (of any kind) from each bot cannot give
        # MIN_BOT_PRS merged Python PRs, so cannot meet criterion 5: skip the file requests. Otherwise files are fetched for all the repo's bot PRs, any state.
        if merged and max(merged.values()) >= C.MIN_BOT_PRS:
            files = files_for(gh, repo["name"], [p for _, p in found])
        return repo, found, files, None
    except Skip as e:
        return repo, [], {}, e


def store(db, repo, found, files):
    """Save one repo's bot PRs to `bot_prs`, and mark the repo as scanned."""
    at = now()
    for bot, p in found:
        paths = files.get(p["id"])                        # None if not fetched / unavailable
        labels = ";".join(x["name"] for x in ((p.get("labels") or {}).get("nodes") or []))
        # Columns, in table order: repo_id, pr_number, node_id, bot, state, created_at,
        # merged_at, closed_at, url, head_ref, base_ref, title, body, labels, segment,
        # ecosystem, files, files_ok, collected_at (see db.SCHEMA).
        db.execute("INSERT OR REPLACE INTO bot_prs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (repo["repo_id"], p["number"], p["id"], bot, p["state"], p["createdAt"],
                    p["mergedAt"], p["closedAt"], p["url"], p["headRefName"], p["baseRefName"],
                    p["title"], p["body"], labels,
                    # segment: the ecosystem Dependabot puts in its branch name, e.g.
                    # 'npm_and_yarn' in dependabot/npm_and_yarn/lodash-4.17.21
                    dependabot_segment(p["headRefName"]) if bot == "dependabot" else None,
                    # ecosystem: js / python / mixed / other, from the changed files.
                    # If files were fetched for this repo but not for this PR, it counts as
                    # 'other'. If files were never fetched (too few bot PRs), it stays None.
                    classify_pr(paths) if paths is not None else
                    ("other" if files else None),
                    json.dumps(paths), paths is not None, at))
    db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?)", (repo["repo_id"], "ok", at))


# SQL condition for "passed every criterion before criterion 5": Stage 2's checks, then
# Stage 3's median weekly normal commits, total commits, and human contributors: here only
# "could pass" (humans + identities awaiting manual review > 2); final_repos applies the
# manual decisions (contributors.verdict).
PASSES = ("r.verdict='pass' AND c.window_human_median >= %d AND c.total_commits >= %d "
          "AND c.contributors_status='ok' AND c.human_contributors + COALESCE(c.review_contributors, 0) >= %d"
          % (C.MIN_MEDIAN_WEEKLY_COMMITS, C.MIN_TOTAL_COMMITS, C.MIN_HUMAN_CONTRIBUTORS))
# SQL fragment selecting the repos still to scan: they pass, and have no successful scan.
TODO = ("FROM repos r JOIN commits c USING(repo_id) LEFT JOIN scans s USING(repo_id) "
        "WHERE " + PASSES + " AND COALESCE(s.status,'') != 'ok'")


def unfinished(db):
    """Repos whose outcome is still open after stages 2-4.

    Adds up: repos Stage 2 has not looked up yet; repos without weekly commit counts; repos
    without a total commit count or human contributor count; and repos Stage 4 still has to
    scan. Zero means the collection is complete."""
    return sum(db.execute(q).fetchone()[0] for q in (
        "SELECT COUNT(*) FROM repos WHERE status IN ('pending','needs_id')",
        "SELECT COUNT(*) FROM repos r LEFT JOIN commits c USING(repo_id) "
        "WHERE r.verdict='pass' AND " + WEEKS_TODO,
        "SELECT COUNT(*) FROM repos r JOIN commits c USING(repo_id) WHERE " + CONTRIBUTORS_TODO,
        "SELECT COUNT(*) FROM repos r JOIN commits c USING(repo_id) "
        "WHERE r.verdict='pass' AND c.total_commits IS NULL",
        "SELECT COUNT(*) " + TODO))


def scan_all(db, gh):
    """Scan every repo that still needs it, several at a time, saving each as it finishes.
    A repo that fails is recorded as 'error' and retried on the next run."""
    rows = [dict(r) for r in db.execute("SELECT r.repo_id, r.node_id, r.name " + TODO +
                                        " ORDER BY r.repo_id")]
    for k, (repo, found, files, err) in enumerate(pmap(lambda r: scan(gh, r), rows)):
        with db:
            if err:
                print("  not scanned: %s (%s); rerun to retry" % (repo["name"], err))
                db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?)",
                           (repo["repo_id"], "error", now()))
            else:
                store(db, repo, found, files)
        if k % 50 == 49:
            print("  stage 4: %d/%d" % (k + 1, len(rows)), flush=True)


def run(db, gh):
    """Run Stage 4: scan the repos, then write the CSV outputs."""
    scan_all(db, gh)
    export(db)


# Columns of each CSV output, in order.
FINAL = ["repo_id", "name", "bot", "ecosystem", "language_share", "primary_language",
         "top5_languages", "stars",
         # activity criterion (normal = non-bot commits), over the study window; all commits
         # and GitHub's last 52 weeks are for reference only
         "median_weekly_normal_commits", "median_weekly_commits", "median_weekly_commits_last_52w",
         "total_commits", "human_contributors",
         # merged PRs from each bot (criterion 5), and those touching Python dependency files
         "dependabot_merged", "dependabot_merged_python", "renovate_merged",
         "renovate_merged_python", "description", "collected_at",
         # quick --per-bot only: in the bot's random sample, and position in its order
         "in_sample", "sample_position"]
PRS = ["repo_id", "repo", "pr_number", "bot", "state", "created_at", "merged_at",
       "closed_at", "url", "title", "head_ref", "base_ref", "labels", "ecosystem",
       "files_changed", "collected_at",
       # filled in by the security step (empty until it has run)
       "is_security_pr", "n_counted_pairs", "n_pairs", "n_updates", "advisory_ecosystems",
       "unmapped_ecosystem", "bot_security_marker", "cve_ids_in_body", "ghsa_ids_in_body",
       "body_truncated"]
PAIRS = ["repo", "pr_number", "bot", "state", "created_at", "url", "ecosystem", "package",
         "old_version", "new_version", "ecosystem_source", "ghsa_id", "cve_id", "severity",
         "advisory_summary", "advisory_published_at", "advisory_github_reviewed_at",
         "advisory_nvd_published_at", "advisory_withdrawn_at", "first_patched_versions",
         "published_before_pr", "counted", "advisory_id_in_body"]


def final_repos(db, decisions=None, waiting=None):
    """Yield one row (a dict with FINAL's columns) for each repo that meets every criterion:
    it passes PASSES, was scanned successfully, meets criterion 5, and has more than 2 human
    contributors after the manual decisions (DATA/contributor_decisions.csv).
    waiting: optional list; repos that meet everything but still need a manual decision on a
    contributor name are appended to it as (repo name, [identities])."""
    decisions = K_contrib.load_decisions() if decisions is None else decisions
    for r in db.execute("SELECT r.*, c.median, c.window_median, c.window_human_median, "
                        "c.total_commits, c.human_contributors, c.contributors_status FROM repos r "
                        "JOIN commits c USING(repo_id) "
                        "JOIN scans s USING(repo_id) WHERE s.status='ok' AND " + PASSES +
                        " ORDER BY r.repo_id"):
        # label: 'dependabot_only' / 'renovate_only' / 'both', or None if criterion 5 fails.
        # n: {bot: {'merged': count, 'merged_python': count}}
        label, n = criterion5(db.execute(
            "SELECT bot, ecosystem, state FROM bot_prs WHERE repo_id=?", (r["repo_id"],)))
        if not label:
            continue
        ids = K_contrib.identities_of(db, r["repo_id"])
        outcome, humans, _ = K_contrib.verdict(ids, decisions)
        if outcome == "review" and waiting is not None:
            waiting.append((r["name"], ids))
        if outcome == "pass":
            row = {"repo_id": r["repo_id"], "name": r["name"], "bot": label,
                   "ecosystem": r["ecosystem"], "language_share": round(r["language_share"], 4),
                   "primary_language": r["primary_language"], "top5_languages": r["languages"],
                   "stars": r["stars"],
                   "median_weekly_normal_commits": r["window_human_median"],
                   "median_weekly_commits": r["window_median"],
                   "total_commits": r["total_commits"],
                   "human_contributors": humans,
                   "median_weekly_commits_last_52w": r["median"],
                   "description": r["description"], "collected_at": r["collected_at"]}
            for b in n:                          # adds dependabot_merged, ...
                for e, v in n[b].items():
                    row["%s_%s" % (b, e)] = v
            yield row


REVIEW = ["name", "decision", "emails", "logins", "n_commits", "repos", "decides_repos"]


def review_rows(db, waiting):
    """Names matching the bot/auto pattern without a decision yet, in repos that meet every
    other criterion. decides_repos: of those, repos whose outcome waits on the check.
    Fill in decision (bot / human) and copy the rows into DATA/contributor_decisions.csv."""
    decisions = K_contrib.load_decisions()
    names = {}
    waiting_names = {r for r, _ in waiting}

    def add(repo, ident):
        for n in K_contrib.flagged_names(ident):
            if K_contrib.norm_name(n) in decisions:
                continue
            e = names.setdefault(K_contrib.norm_name(n), {
                "name": n, "decision": "", "emails": set(), "logins": set(), "n_commits": 0,
                "repos": set(), "decides_repos": set()})
            e["emails"].update(ident["emails"]); e["logins"].update(ident["logins"])
            e["n_commits"] += ident["n_commits"]; e["repos"].add(repo)
            if repo in waiting_names:
                e["decides_repos"].add(repo)

    for repo, ids in waiting:
        for i in ids:
            if i["rule"] == "name_pattern":
                add(repo, i)
    out = []
    for e in sorted(names.values(), key=lambda e: (-len(e["decides_repos"]), e["name"].lower())):
        out.append({k: ";".join(sorted(v)) if isinstance(v, set) else v for k, v in e.items()})
    return out


def out_dir():
    """Folder this run writes its CSVs to."""
    return C.OUT or C.DATA


def find_output(name):
    """Newest earlier copy of an output file: the latest run folder that has it, else data/."""
    runs = C.DATA / C.RUNS
    # Run folders are named by UTC time, so sorting their names newest-first sorts by date.
    for folder in sorted(runs.iterdir(), reverse=True) if runs.is_dir() else ():
        if (folder / name).exists():
            return folder / name
    return C.DATA / name if (C.DATA / name).exists() else None


def write(name, fields, rows):
    """Write `rows` (dicts) to the CSV file `name` in this run's folder, with the columns
    `fields` in that order. Keys not in `fields` are left out."""
    out_dir().mkdir(parents=True, exist_ok=True)
    with open(out_dir() / name, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def export(db):
    """Write the four CSV outputs from the database, and print a short summary."""
    # final_repos.csv: one row per repo meeting every criterion. annotate adds the sampling
    # columns when the quick --per-bot mode is in use.
    waiting = []
    final = annotate(db, list(final_repos(db, waiting=waiting)))
    write("final_repos.csv", FINAL, final)
    review = review_rows(db, waiting)
    write("contributors_to_review.csv", REVIEW, review)
    # bot_prs.csv: the bot PRs of the final repos, joined with the security step's results
    # (sec = the PRS columns from is_security_pr onwards; empty if that step has not run).
    sec = PRS[PRS.index("is_security_pr"):]
    prs = (dict(r) for f in final for r in db.execute(
        "SELECT b.repo_id, ? AS repo, b.pr_number, b.bot, b.state, b.created_at, b.merged_at, "
        "b.closed_at, b.url, b.title, b.head_ref, b.base_ref, b.labels, b.ecosystem, "
        "b.files AS files_changed, b.collected_at, " + ", ".join("s." + c for c in sec) +
        " FROM bot_prs b LEFT JOIN pr_security s USING(repo_id, pr_number) "
        "WHERE b.repo_id=? ORDER BY b.pr_number", (f["name"], f["repo_id"])))
    write("bot_prs.csv", PRS, prs)
    # security_pairs.csv: each (PR, security advisory) pair the security step matched.
    pairs = (dict(r) for f in final for r in db.execute(
        "SELECT ? AS repo, p.*, b.bot, b.state, b.created_at, b.url FROM security_pairs p "
        "JOIN bot_prs b USING(repo_id, pr_number) WHERE p.repo_id=? "
        "ORDER BY p.pr_number, p.ghsa_id", (f["name"], f["repo_id"])))
    write("security_pairs.csv", PAIRS, pairs)
    # dependabot_segments.csv: a sanity check of the file-based classification. Dependabot
    # names the ecosystem in its branch name (npm_and_yarn, pip, ...); this table counts how
    # often each branch segment goes with each file-based class (js / python / ...).
    cross = [dict(r) for r in db.execute(
        "SELECT segment, ecosystem, COUNT(*) AS n_prs FROM bot_prs WHERE bot='dependabot' "
        "AND ecosystem IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2")]
    write("dependabot_segments.csv", ["segment", "ecosystem", "n_prs"], cross)
    print("Final repos: %d" % len(final))
    if waiting:
        print("Repos waiting for a manual contributor check: %d (%d names in "
              "contributors_to_review.csv; copy decided rows into %s)"
              % (len(waiting), len(review), C.DATA / K_contrib.DECISIONS))
    print("Dependabot branch segment x file-based class:")
    for c in cross:
        print("  %-28s %-7s %d" % (c["segment"], c["ecosystem"], c["n_prs"]))
    bad = db.execute("SELECT COUNT(*) FROM bot_prs WHERE ecosystem IS NOT NULL "
                     "AND files_ok=0").fetchone()[0]
    print("PRs whose files GitHub could not return (counted as other): %d" % bad)
