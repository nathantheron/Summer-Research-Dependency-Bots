"""Stage 4: bot PRs opened in the window (any state), changed files, criterion 5, outputs."""
import csv
import json
from collections import Counter

from . import config as C
from .classify import bot_of, classify_pr, criterion5, dependabot_segment, in_window
from .db import now
from .github import GraphQLError, pmap
from .sampling import annotate

LIST = """query($id: ID!, $cursor: String, $n: Int!) { node(id: $id) { ... on Repository {
  databaseId
  pullRequests(first: $n, after: $cursor, orderBy: {field: CREATED_AT, direction: DESC}) {
    pageInfo { hasNextPage endCursor }
    nodes { id number title state createdAt mergedAt closedAt url headRefName baseRefName
            body labels(first: 20) { nodes { name } }
            author { __typename login } } } } } }"""

FILES = """query($ids: [ID!]!) { nodes(ids: $ids) { ... on PullRequest {
  id files(first: 100) { pageInfo { hasNextPage endCursor } nodes { path } } } } }"""

MORE = """query($id: ID!, $cursor: String) { node(id: $id) { ... on PullRequest {
  files(first: 100, after: $cursor) { pageInfo { hasNextPage endCursor } nodes { path } } } } }"""


class Skip(Exception):
    """This repo cannot be read now; left unscanned and reported."""


def page(gh, node_id, cursor):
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
    is safe; PRs opened during the scan are after the window and not needed."""
    out, cursor = {}, None
    while True:
        p = page(gh, node_id, cursor)
        nodes = [n for n in p["nodes"] if n]
        for n in nodes:
            out[n["number"]] = n
        if not p["pageInfo"]["hasNextPage"] or (nodes and nodes[-1]["createdAt"] < C.START):
            return out
        cursor = p["pageInfo"]["endCursor"]


def bot_prs(gh, node_id):
    """(bot, PR) for bot PRs opened in [START, END_EXCLUSIVE), any state."""
    return [(bot_of(p["author"]), p) for p in list_prs(gh, node_id).values()
            if bot_of(p["author"]) and in_window(p["createdAt"])]


def files_for(gh, repo_name, prs):
    """{node id: list of paths, or None if GitHub cannot provide them}."""
    ids = [p["id"] for p in prs]
    number = {p["id"]: p["number"] for p in prs}
    out = {}

    def fetch(chunk):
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
    paths = []
    for p in range(1, 31):
        r = gh.rest("/repos/%s/pulls/%d/files" % (repo_name, number), per_page=100, page=p)
        if r.status_code != 200:
            return None
        paths += [f["filename"] for f in r.json()]
        if len(r.json()) < 100:
            break
    return paths


def scan(gh, repo):
    """Network only: (repo, [(bot, pr)], {pr id: paths}, error)."""
    try:
        found = bot_prs(gh, repo["node_id"])
        per_bot = Counter(b for b, _ in found)
        files = {}
        # Fewer than 10 PRs from each bot cannot meet criterion 5: skip the file requests.
        if per_bot and max(per_bot.values()) >= C.MIN_BOT_PRS:
            files = files_for(gh, repo["name"], [p for _, p in found])
        return repo, found, files, None
    except Skip as e:
        return repo, [], {}, e


def store(db, repo, found, files):
    at = now()
    for bot, p in found:
        paths = files.get(p["id"])
        labels = ";".join(x["name"] for x in ((p.get("labels") or {}).get("nodes") or []))
        db.execute("INSERT OR REPLACE INTO bot_prs VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (repo["repo_id"], p["number"], p["id"], bot, p["state"], p["createdAt"],
                    p["mergedAt"], p["closedAt"], p["url"], p["headRefName"], p["baseRefName"],
                    p["title"], p["body"], labels,
                    dependabot_segment(p["headRefName"]) if bot == "dependabot" else None,
                    classify_pr(paths) if paths is not None else
                    ("other" if files else None),
                    json.dumps(paths), paths is not None, at))
    db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?)", (repo["repo_id"], "ok", at))


PASSES = ("r.verdict='pass' AND c.median >= %d AND c.total_commits >= %d"
          % (C.MIN_MEDIAN_WEEKLY_COMMITS, C.MIN_TOTAL_COMMITS))
TODO = ("FROM repos r JOIN commits c USING(repo_id) LEFT JOIN scans s USING(repo_id) "
        "WHERE " + PASSES + " AND COALESCE(s.status,'') != 'ok'")


def unfinished(db):
    """Repos whose outcome is still open after stages 2-4."""
    return sum(db.execute(q).fetchone()[0] for q in (
        "SELECT COUNT(*) FROM repos WHERE status IN ('pending','needs_id')",
        "SELECT COUNT(*) FROM repos r LEFT JOIN commits c USING(repo_id) "
        "WHERE r.verdict='pass' AND COALESCE(c.status,'pending')='pending'",
        "SELECT COUNT(*) FROM repos r JOIN commits c USING(repo_id) "
        "WHERE r.verdict='pass' AND c.total_commits IS NULL",
        "SELECT COUNT(*) " + TODO))


def scan_all(db, gh):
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
    scan_all(db, gh)
    export(db)


FINAL = ["repo_id", "name", "bot", "ecosystem", "language_share", "primary_language",
         "top5_languages", "stars", "median_weekly_commits", "dependabot_js",
         "dependabot_python", "dependabot_mixed", "renovate_js", "renovate_python",
         "renovate_mixed", "description", "collected_at",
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


def final_repos(db):
    for r in db.execute("SELECT r.*, c.median FROM repos r JOIN commits c USING(repo_id) "
                        "JOIN scans s USING(repo_id) WHERE s.status='ok' AND " + PASSES +
                        " ORDER BY r.repo_id"):
        label, n = criterion5(db.execute(
            "SELECT bot, ecosystem FROM bot_prs WHERE repo_id=?", (r["repo_id"],)))
        if label:
            row = {"repo_id": r["repo_id"], "name": r["name"], "bot": label,
                   "ecosystem": r["ecosystem"], "language_share": round(r["language_share"], 4),
                   "primary_language": r["primary_language"], "top5_languages": r["languages"],
                   "stars": r["stars"], "median_weekly_commits": r["median"],
                   "description": r["description"], "collected_at": r["collected_at"]}
            for b in n:
                for e, v in n[b].items():
                    row["%s_%s" % (b, e)] = v
            yield row


def out_dir():
    """Folder this run writes its CSVs to."""
    return C.OUT or C.DATA


def find_output(name):
    """Newest earlier copy of an output file: the latest run folder that has it, else data/."""
    runs = C.DATA / C.RUNS
    for folder in sorted(runs.iterdir(), reverse=True) if runs.is_dir() else ():
        if (folder / name).exists():
            return folder / name
    return C.DATA / name if (C.DATA / name).exists() else None


def write(name, fields, rows):
    out_dir().mkdir(parents=True, exist_ok=True)
    with open(out_dir() / name, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fields, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)


def export(db):
    final = annotate(db, list(final_repos(db)))
    write("final_repos.csv", FINAL, final)
    sec = PRS[PRS.index("is_security_pr"):]
    prs = (dict(r) for f in final for r in db.execute(
        "SELECT b.repo_id, ? AS repo, b.pr_number, b.bot, b.state, b.created_at, b.merged_at, "
        "b.closed_at, b.url, b.title, b.head_ref, b.base_ref, b.labels, b.ecosystem, "
        "b.files AS files_changed, b.collected_at, " + ", ".join("s." + c for c in sec) +
        " FROM bot_prs b LEFT JOIN pr_security s USING(repo_id, pr_number) "
        "WHERE b.repo_id=? ORDER BY b.pr_number", (f["name"], f["repo_id"])))
    write("bot_prs.csv", PRS, prs)
    pairs = (dict(r) for f in final for r in db.execute(
        "SELECT ? AS repo, p.*, b.bot, b.state, b.created_at, b.url FROM security_pairs p "
        "JOIN bot_prs b USING(repo_id, pr_number) WHERE p.repo_id=? "
        "ORDER BY p.pr_number, p.ghsa_id", (f["name"], f["repo_id"])))
    write("security_pairs.csv", PAIRS, pairs)
    cross = [dict(r) for r in db.execute(
        "SELECT segment, ecosystem, COUNT(*) AS n_prs FROM bot_prs WHERE bot='dependabot' "
        "AND ecosystem IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2")]
    write("dependabot_segments.csv", ["segment", "ecosystem", "n_prs"], cross)
    print("Final repos: %d" % len(final))
    print("Dependabot branch segment x file-based class:")
    for c in cross:
        print("  %-28s %-7s %d" % (c["segment"], c["ecosystem"], c["n_prs"]))
    bad = db.execute("SELECT COUNT(*) FROM bot_prs WHERE ecosystem IS NOT NULL "
                     "AND files_ok=0").fetchone()[0]
    print("PRs whose files GitHub could not return (counted as other): %d" % bad)
