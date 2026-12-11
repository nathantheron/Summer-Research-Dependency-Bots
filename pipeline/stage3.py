"""Stage 3: median weekly commits (criterion 4) and total commits."""
import json
from urllib.parse import parse_qs, urlparse

from . import config as C
from .classify import median_commits
from .db import now
from .github import pmap


def run(db, gh, rounds=C.STATS_ROUNDS):
    with db:
        db.execute("INSERT OR IGNORE INTO commits(repo_id, status) "
                   "SELECT repo_id, 'pending' FROM repos WHERE verdict='pass'")
    count_commits(db, gh)
    for rnd in range(rounds):
        rows = db.execute("SELECT c.repo_id, r.name FROM commits c JOIN repos r USING(repo_id) "
                          "WHERE c.status='pending' ORDER BY c.repo_id").fetchall()
        if not rows:
            break
        if rnd:          # the first pass made GitHub start computing; back off, then retry
            gh.pause(min(15 * 2 ** (rnd - 1), 300))
        print("  stage 3 pass %d: %d repos" % (rnd + 1, len(rows)), flush=True)
        work = [dict(r) for r in rows]
        for r, resp in pmap(lambda r: (r, gh.rest(
                "/repos/%s/stats/commit_activity" % r["name"])), work):
            store(db, r, resp)
    left = db.execute("SELECT COUNT(*) FROM commits WHERE status='pending'").fetchone()[0]
    if left:
        print("  %d repos still without stats; rerun stage3 (they are not rejected)" % left)


def total_commits(resp):
    """Commits on the default branch from GET /commits?per_page=1: the page number of
    rel="last", else the items returned. None = try again later."""
    if resp.status_code in (403, 404, 409, 451):     # 409: empty repository
        return 0
    if resp.status_code != 200:
        return None
    for part in (resp.headers.get("Link") or "").split(","):
        if 'rel="last"' in part:
            url = part.split(";")[0].strip(" <>")
            return int(parse_qs(urlparse(url).query)["page"][0])
    return len(resp.json())


def count_commits(db, gh):
    rows = [dict(r) for r in db.execute(
        "SELECT c.repo_id, r.name FROM commits c JOIN repos r USING(repo_id) "
        "WHERE r.verdict='pass' AND c.total_commits IS NULL ORDER BY c.repo_id")]
    if not rows:
        return
    print("  stage 3: counting commits of %d repos" % len(rows), flush=True)
    for r, resp in pmap(lambda r: (r, gh.rest("/repos/%s/commits" % r["name"], per_page=1)), rows):
        n = total_commits(resp)
        if n is not None:
            with db:
                db.execute("UPDATE commits SET total_commits=? WHERE repo_id=?", (n, r["repo_id"]))


def store(db, r, resp):
    status, med, weeks = "pending", None, None
    if resp.status_code == 200:
        body = resp.json()
        if isinstance(body, list) and len(body) == 52:
            weeks = [w["total"] for w in body]
            status, med = "ok", median_commits(weeks)
        else:
            status = "no_data"
    elif resp.status_code in (204, 409, 422):
        status = "no_data"
    elif resp.status_code in (403, 404, 451):
        status = "gone"
    if status != "pending":
        with db:
            db.execute("UPDATE commits SET status=?, median=?, weeks=?, collected_at=? "
                       "WHERE repo_id=?", (status, med, json.dumps(weeks), now(), r["repo_id"]))
