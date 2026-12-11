"""Stage 2: repository metadata in GraphQL batches; criteria 1-3, dates, language focus."""
import json
import random

from . import config as C
from .classify import check_repo, language_share, utc
from .db import get_meta, now, set_meta
from .github import GraphQLError, pmap

FIELDS = """{ id databaseId nameWithOwner isFork isArchived stargazerCount description createdAt
  defaultBranchRef { target { ... on Commit { committedDate } } }
  primaryLanguage { name }
  languages(first: 5, orderBy: {field: SIZE, direction: DESC}) {
    totalSize edges { size node { name } } } }"""


def build_query(names):
    decl, body, var = [], [], {}
    for i, full in enumerate(names):
        owner, _, name = full.partition("/")
        var["o%d" % i], var["n%d" % i] = owner, name
        decl.append("$o%d: String!, $n%d: String!" % (i, i))
        body.append("r%d: repository(owner: $o%d, name: $n%d) %s" % (i, i, i, FIELDS))
    return "query(%s) {\n%s\n}" % (", ".join(decl), "\n".join(body)), var


def load_repos(db, sample=None):
    """One row per repo id; lookup name = the name with most events."""
    ids = [r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates ORDER BY repo_id")]
    if not ids:
        raise SystemExit("No candidates: run stage1 first.")
    chosen = str(sample or "all")
    before = get_meta(db, "sample")
    if before is not None:
        if before != chosen:
            raise SystemExit("Stage 2 was started with sample=%s; cannot switch to %s."
                             % (before, chosen))
        return
    if sample:
        ids = random.Random(C.SEED).sample(ids, min(sample, len(ids)))
    keep = set(ids)
    best = {}
    for r in db.execute("SELECT repo_id, repo_name, SUM(n_events) n FROM candidates "
                        "GROUP BY 1, 2 ORDER BY n DESC, repo_name"):
        if r["repo_id"] in keep:
            best.setdefault(r["repo_id"], r["repo_name"])
    with db:
        db.executemany("INSERT INTO repos(repo_id, lookup_name) VALUES(?,?)", best.items())
    set_meta(db, "sample", chosen)


def store(db, repo_id, n):
    langs = {e["node"]["name"]: e["size"] for e in n["languages"]["edges"]}
    total = n["languages"]["totalSize"]
    primary = (n["primaryLanguage"] or {}).get("name")
    eco, share = language_share(primary, langs, total)
    created = utc(n["createdAt"])
    head = ((n.get("defaultBranchRef") or {}).get("target") or {}).get("committedDate")
    last = utc(head) or ""                       # "" = no commits: fails the last-commit check
    verdict = check_repo(n["isFork"], n["isArchived"], n["stargazerCount"], eco, share,
                         created, last)
    db.execute("UPDATE repos SET status='done', node_id=?, name=?, is_fork=?, is_archived=?, "
               "stars=?, primary_language=?, languages=?, total_bytes=?, description=?, "
               "ecosystem=?, language_share=?, verdict=?, collected_at=?, created_at=?, "
               "last_commit_at=? WHERE repo_id=?",
               (n["id"], n["nameWithOwner"], n["isFork"], n["isArchived"], n["stargazerCount"],
                primary, json.dumps(langs), total, n["description"], eco, share, verdict,
                now(), created, last, repo_id))


def recheck(db):
    """Apply the current criteria (config.py) to repos looked up earlier. Repos that pass but
    were looked up before the date criteria existed are queued for a new lookup."""
    rows = db.execute("SELECT * FROM repos WHERE status='done'").fetchall()
    refetch = changed = 0
    with db:
        for r in rows:
            eco, share = language_share(r["primary_language"], json.loads(r["languages"] or "{}"),
                                        r["total_bytes"])
            verdict = check_repo(r["is_fork"], r["is_archived"], r["stars"], eco, share,
                                 r["created_at"], r["last_commit_at"])
            if verdict == "pass" and r["created_at"] is None:
                db.execute("UPDATE repos SET status='pending' WHERE repo_id=?", (r["repo_id"],))
                refetch += 1
            elif (verdict, eco, share) != (r["verdict"], r["ecosystem"], r["language_share"]):
                db.execute("UPDATE repos SET ecosystem=?, language_share=?, verdict=? "
                           "WHERE repo_id=?", (eco, share, verdict, r["repo_id"]))
                changed += 1
    if refetch or changed:
        print("  criteria recheck: %d verdicts changed, %d repos to look up again for their "
              "dates" % (changed, refetch), flush=True)


def batch(gh, rows):
    """Network only: [(repo id, new status or None, node)]."""
    query, var = build_query([r["lookup_name"] for r in rows])
    try:
        data, errors = gh.graphql(query, var)
    except GraphQLError as e:
        if len(rows) == 1:
            print("  left pending: %s (%s)" % (rows[0]["lookup_name"], e))
            return []
        mid = len(rows) // 2
        return batch(gh, rows[:mid]) + batch(gh, rows[mid:])
    out = []
    for i, r in enumerate(rows):
        alias = "r%d" % i
        node = data.get(alias)
        if node and node["databaseId"] == r["repo_id"]:
            out.append((r["repo_id"], None, node))
        elif node or errors.get(alias) in ("NOT_FOUND", "FORBIDDEN"):
            # A different databaseId means the old name now belongs to another repo.
            status = "unresolved" if r["by_id"] else "needs_id" if node else "not_found"
            out.append((r["repo_id"], status, None))
        # any other error: stays pending for the next run
    return out


def by_name(db, gh):
    rows = [dict(r) for r in db.execute("SELECT repo_id, lookup_name, by_id FROM repos "
                                        "WHERE status='pending' ORDER BY repo_id")]
    chunks = [rows[i:i + C.GRAPHQL_BATCH] for i in range(0, len(rows), C.GRAPHQL_BATCH)]
    for k, result in enumerate(pmap(lambda c: batch(gh, c), chunks)):
        with db:
            for repo_id, status, node in result:
                if node:
                    store(db, repo_id, node)
                else:
                    db.execute("UPDATE repos SET status=? WHERE repo_id=?", (status, repo_id))
        if k % 50 == 0:
            print("  stage 2: batch %d/%d" % (k + 1, len(chunks)), flush=True)


def by_id(db, gh, statuses):
    ids = [r[0] for s in statuses for r in
           db.execute("SELECT repo_id FROM repos WHERE status=?", (s,))]
    if not ids:
        return
    print("  resolving %d repos by id (1 REST call each)" % len(ids), flush=True)
    for repo_id, resp in pmap(lambda i: (i, gh.rest("/repositories/%d" % i)), ids):
        with db:
            if resp.status_code == 200 and resp.json().get("id") == repo_id:
                db.execute("UPDATE repos SET status='pending', by_id=1, lookup_name=? "
                           "WHERE repo_id=?", (resp.json()["full_name"], repo_id))
            elif resp.status_code in (403, 404, 451):
                db.execute("UPDATE repos SET status='gone' WHERE repo_id=?", (repo_id,))
    by_name(db, gh)


def run(db, gh, sample=None):
    load_repos(db, sample)
    recheck(db)
    by_name(db, gh)
    by_id(db, gh, ("needs_id", "not_found"))
