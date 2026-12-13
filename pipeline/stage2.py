"""Stage 2: repository metadata in GraphQL batches; criteria 1-3, dates, language focus.

What this stage does
--------------------
For every candidate repo from Stage 1, it asks GitHub for the repo's details (fork? archived?
stars, languages, creation date, date of the newest commit) and checks them against the
criteria in config.py (via classify.check_repo). The result is a *verdict* for each repo:
'pass', or the name of the first criterion it failed ('fork', 'archived', 'stars', 'created',
'last_commit', 'primary_language', 'language_share').

Input:  the `candidates` table (Stage 1).
Output: the `repos` table, one row per repo id, with its details and verdict.

How repos are looked up
-----------------------
GitHub's GraphQL API lets one request ask about many repos at once, so repos are looked up
in batches of GRAPHQL_BATCH, by name. Names can be out of date: a repo may have been renamed,
deleted, or its old name may now belong to a different repo. A repo whose name lookup fails
is looked up again by its numeric id (which never changes) through the REST API.

`repos.status` tracks where each repo is in this process:
    pending     not looked up yet (or queued to be looked up again)
    done        looked up; details and verdict stored
    needs_id    the name now belongs to a different repo; look it up by id
    not_found   GitHub has nothing under that name; look it up by id
    gone        the id lookup says the repo was deleted, made private or blocked
    unresolved  found by id, but the lookup by its current name still failed

Every step saves its progress to the database, so the stage can be stopped and rerun: it
carries on with whatever is still pending.
"""
import json
import random

from . import config as C
from .classify import check_repo, language_share, utc
from .db import get_meta, now, set_meta
from .github import GraphQLError, pmap

# The fields asked for each repo (GraphQL syntax). defaultBranchRef...committedDate is the
# date of the newest commit on the default branch; languages gives the five largest
# languages by bytes of code, plus the total bytes of all languages.
FIELDS = """{ id databaseId nameWithOwner isFork isArchived stargazerCount description createdAt
  defaultBranchRef { target { ... on Commit { committedDate } } }
  primaryLanguage { name }
  languages(first: 5, orderBy: {field: SIZE, direction: DESC}) {
    totalSize edges { size node { name } } } }"""


def build_query(names):
    """Build one GraphQL query that looks up several repos at once.

    names: ['owner/repo', ...]. Each repo gets an alias r0, r1, r2, ... so the answers can be
    matched back to the names, and its owner and name are passed as variables ($o0, $n0, ...)
    rather than pasted into the query text. Returns (query text, variables)."""
    decl, body, var = [], [], {}
    for i, full in enumerate(names):
        owner, _, name = full.partition("/")             # 'octo/hello' -> 'octo', 'hello'
        var["o%d" % i], var["n%d" % i] = owner, name
        decl.append("$o%d: String!, $n%d: String!" % (i, i))
        body.append("r%d: repository(owner: $o%d, name: $n%d) %s" % (i, i, i, FIELDS))
    return "query(%s) {\n%s\n}" % (", ".join(decl), "\n".join(body)), var


def load_repos(db, sample=None):
    """Fill the `repos` table from the candidates: one row per repo id; lookup name = the
    name with most events.

    sample: if given, use only that many randomly chosen repos (for a quick trial run). The
    random choice uses a fixed seed (config.SEED), so it is the same on every run. Once
    chosen, the sample size cannot change, because the repos table was built from it."""
    ids = [r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates ORDER BY repo_id")]
    if not ids:
        raise SystemExit("No candidates: run stage1 first.")
    chosen = str(sample or "all")
    before = get_meta(db, "sample")
    if before is not None:          # the repos table was already filled on an earlier run
        if before != chosen:
            raise SystemExit("Stage 2 was started with sample=%s; cannot switch to %s."
                             % (before, chosen))
        return
    if sample:
        ids = random.Random(C.SEED).sample(ids, min(sample, len(ids)))
    keep = set(ids)
    # A renamed repo appears in the candidates under several names. Rows come out with the
    # most events first, and setdefault keeps only the first name seen for each repo id.
    best = {}
    for r in db.execute("SELECT repo_id, repo_name, SUM(n_events) n FROM candidates "
                        "GROUP BY 1, 2 ORDER BY n DESC, repo_name"):
        if r["repo_id"] in keep:
            best.setdefault(r["repo_id"], r["repo_name"])
    with db:
        db.executemany("INSERT INTO repos(repo_id, lookup_name) VALUES(?,?)", best.items())
    set_meta(db, "sample", chosen)


def store(db, repo_id, n):
    """Save one repo's GitHub details (`n`, a GraphQL answer) and its verdict."""
    langs = {e["node"]["name"]: e["size"] for e in n["languages"]["edges"]}   # {lang: bytes}
    total = n["languages"]["totalSize"]
    primary = (n["primaryLanguage"] or {}).get("name")
    # eco: 'js' or 'python' (from the primary language), or None.
    # share: fraction of all code bytes written in that ecosystem's languages.
    eco, share = language_share(primary, langs, total)
    created = utc(n["createdAt"])
    # Newest commit date. The chain of `or {}` copes with repos that have no default branch.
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
    were looked up before the date criteria existed are queued for a new lookup.

    This means a criterion can be changed in config.py without asking GitHub again for every
    repo: the stored details are simply checked again."""
    rows = db.execute("SELECT * FROM repos WHERE status='done'").fetchall()
    refetch = changed = 0
    with db:
        for r in rows:
            eco, share = language_share(r["primary_language"], json.loads(r["languages"] or "{}"),
                                        r["total_bytes"])
            verdict = check_repo(r["is_fork"], r["is_archived"], r["stars"], eco, share,
                                 r["created_at"], r["last_commit_at"])
            if verdict == "pass" and r["created_at"] is None:
                # No creation date stored: this repo was looked up by an older version of the
                # pipeline. Look it up again so the date criteria can be checked.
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
    """Network only: [(repo id, new status or None, node)].

    Looks up one batch of repos by name. For each repo it returns either its details (node)
    or, if GitHub could not find it, the status to record instead. It does not write to the
    database: that is left to the caller (see github.pmap for why).

    If GitHub rejects the whole query, the batch is split in half and each half is tried on
    its own, again and again, until the one repo causing the problem is isolated and left
    pending; the others still get looked up."""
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
        alias = "r%d" % i                    # the alias build_query gave this repo
        node = data.get(alias)
        if node and node["databaseId"] == r["repo_id"]:
            out.append((r["repo_id"], None, node))          # found, and it is the right repo
        elif node or errors.get(alias) in ("NOT_FOUND", "FORBIDDEN"):
            # A different databaseId means the old name now belongs to another repo.
            # by_id = 1 means this name already came from an id lookup, so there is nothing
            # left to try: 'unresolved'. Otherwise mark it for a lookup by id.
            status = "unresolved" if r["by_id"] else "needs_id" if node else "not_found"
            out.append((r["repo_id"], status, None))
        # any other error: stays pending for the next run
    return out


def by_name(db, gh):
    """Look up every pending repo by name, in batches, several batches at a time."""
    rows = [dict(r) for r in db.execute("SELECT repo_id, lookup_name, by_id FROM repos "
                                        "WHERE status='pending' ORDER BY repo_id")]
    chunks = [rows[i:i + C.GRAPHQL_BATCH] for i in range(0, len(rows), C.GRAPHQL_BATCH)]
    # pmap sends the batches in parallel; each result is saved as soon as it arrives, so an
    # interrupted run loses at most the batches still in flight.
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
    """Retry repos whose name lookup failed, using their numeric id.

    GET /repositories/<id> returns the repo's current name even after a rename. That name
    becomes the new lookup name, the repo goes back to 'pending', and by_name looks it up
    again to get the full details."""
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
                # 403 forbidden / 404 not found / 451 blocked for legal reasons
                db.execute("UPDATE repos SET status='gone' WHERE repo_id=?", (repo_id,))
            # any other answer (e.g. a server error): left as it is, retried on the next run
    by_name(db, gh)


def run(db, gh, sample=None):
    """Run Stage 2: fill the repos table, apply the current criteria to repos already looked
    up, look up the rest by name, then retry the failures by id."""
    load_repos(db, sample)
    recheck(db)
    by_name(db, gh)
    by_id(db, gh, ("needs_id", "not_found"))
