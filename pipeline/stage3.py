"""Stage 3: median weekly normal commits, total commits, human contributors.

The activity criterion uses weekly counts of normal (non-bot) commits over the study window
(count_weeks, GraphQL).
GitHub's last-52-weeks statistics (REST stats/commit_activity) are still collected, for
reference only: they cover the year before collection, not the window.

What this stage does
--------------------
For every repo that passed Stage 2 (verdict = 'pass'), it collects:

1. Weekly commit counts over the study window (count_weeks): all commits, and commits
   authored by bots (config.BOT_COMMIT_EMAILS). Normal commits = all - bot. Their median
   must be at least MIN_MEDIAN_WEEKLY_COMMITS.
2. Total commits on the default branch, all time (count_commits). Repos need at least
   MIN_TOTAL_COMMITS.
3. Human contributors (count_contributors, see contributors.py), for repos that pass 1 and 2:
   distinct commit authors in the window from git log, identities merged by email/name, bots
   removed. Repos need more than 2 (MIN_HUMAN_CONTRIBUTORS).
4. GitHub's own statistics for the last 52 weeks (the loop in `run`). Kept for reference
   only; no criterion uses them.

Input:  `repos` rows with verdict = 'pass' (Stage 2).
Output: the `commits` table, one row per repo. The criteria themselves are applied in
        Stage 4 (see stage4.PASSES).

A repo whose numbers could not be collected stays 'pending' and is retried on the next run.
"""
import json
from urllib.parse import parse_qs, urlparse

from . import config as C
from . import contributors as K_contrib
from .classify import activity_weeks, median_commits
from .db import now
from .github import GraphQLError, pmap


def run(db, gh, rounds=C.STATS_ROUNDS):
    """Run Stage 3. `rounds`: how many passes to make over repos whose last-52-weeks
    statistics GitHub has not finished computing yet."""
    # Make a `commits` row for each repo that passed Stage 2 (existing rows are kept).
    with db:
        db.execute("INSERT OR IGNORE INTO commits(repo_id, status, window_status) "
                   "SELECT repo_id, 'pending', 'pending' FROM repos WHERE verdict='pass'")
    count_commits(db, gh)
    count_weeks(db, gh)
    count_contributors(db, gh)          # needs the two counts above

    # Last-52-weeks statistics (reference only). GitHub computes these on request: the first
    # request for a repo often gets "202 Accepted, still computing" and no data. So the repos
    # are asked again in several passes, waiting longer before each one.
    for rnd in range(rounds):
        rows = db.execute("SELECT c.repo_id, r.name FROM commits c JOIN repos r USING(repo_id) "
                          "WHERE c.status='pending' ORDER BY c.repo_id").fetchall()
        if not rows:
            break
        if rnd:          # the first pass made GitHub start computing; back off, then retry
            gh.pause(min(15 * 2 ** (rnd - 1), 300))      # 15 s, 30 s, 60 s, ... up to 5 min
        print("  stage 3 pass %d: %d repos" % (rnd + 1, len(rows)), flush=True)
        work = [dict(r) for r in rows]
        for r, resp in pmap(lambda r: (r, gh.rest(
                "/repos/%s/stats/commit_activity" % r["name"])), work):
            store(db, r, resp)
    left = db.execute("SELECT COUNT(*) FROM commits WHERE status='pending'").fetchone()[0]
    if left:
        print("  %d repos still without last-52-weeks stats (reference only, not a criterion); "
              "rerun stage3 to fill them in" % left)


def weeks_query(weeks):
    """Commit counts of the default branch for each (since, until) week, by repo node id.

    One query asks for many weeks at once: each week gets two aliases, w0, w1, ... holding
    the number of commits made between its `since` and `until` times, and b0, b1, ... the
    number of those authored by one of the bot emails (GitHub matches any of them)."""
    emails = ", ".join('"%s"' % e for e in C.BOT_COMMIT_EMAILS)
    fields = "\n".join(
        'w%d: history(since: "%s", until: "%s") { totalCount }\n'
        'b%d: history(since: "%s", until: "%s", author: {emails: [%s]}) { totalCount }'
        % (i, s, u, i, s, u, emails) for i, (s, u) in enumerate(weeks))
    return ("query($id: ID!) { node(id: $id) { ... on Repository { defaultBranchRef { "
            "target { ... on Commit {\n%s\n} } } } } }" % fields)


def fetch_weeks(gh, node_id, weeks, size=None):
    """Network only: ('ok', [(all commits, bot commits) per week]) | ('no_data', None)
    (empty repo, no default branch) | ('gone', None) | ('pending', None) (failed even in
    small queries; retried on the next run). Queries of `size` weeks, halved down to 4 if GitHub fails on one.

    Asking for many weeks in one query is fast but can time out on GitHub's side for very
    busy repos. When that happens, the failed part is asked again in smaller pieces."""
    size = size or C.WEEKS_PER_QUERY
    counts = []
    for i in range(0, len(weeks), size):
        part = weeks[i:i + size]
        try:
            data, errors = gh.graphql(weeks_query(part), {"id": node_id})
        except GraphQLError:
            data, errors = None, {}             # the whole query failed
        node = (data or {}).get("node")
        if data is not None and node is None:
            # GitHub answered but has no repo under this id: deleted or made private
            # ('gone'), unless the error was something else, which may be temporary.
            return ("gone" if errors.get("node") in ("NOT_FOUND", "FORBIDDEN", None) else "pending"), None
        if node is not None and not node.get("defaultBranchRef"):
            return "no_data", None              # empty repo: no branch, so no commits
        target = (node or {}).get("defaultBranchRef", {}).get("target") or {}
        # (all, bot) per week in this part; None where GitHub left a count out.
        got = [((target.get("w%d" % k) or {}).get("totalCount"),
                (target.get("b%d" % k) or {}).get("totalCount")) for k in range(len(part))]
        if data is None or any(None in g for g in got):
            if size <= 4:                       # already tiny and still failing: give up for now
                return "pending", None
            status, sub = fetch_weeks(gh, node_id, part, max(4, size // 2))
            if status != "ok":
                return status, None
            got = sub
        counts.extend(got)
    return "ok", counts


# Repos whose weekly counts are still to collect: never collected, or collected before bot
# commits were counted (window_status 'ok' but no window_human_median).
WEEKS_TODO = ("(COALESCE(c.window_status,'pending')='pending' OR "
              "(c.window_status='ok' AND c.window_human_median IS NULL))")


def human_weeks(pairs):
    """[(all, bot) per week] -> [normal (non-bot) commits per week]."""
    return [max(0, total - bot) for total, bot in pairs]


def count_weeks(db, gh):
    """Activity criterion: median weekly normal (non-bot) commits over the study window."""
    rows = [dict(r) for r in db.execute(
        "SELECT c.repo_id, r.name, r.node_id FROM commits c JOIN repos r USING(repo_id) "
        "WHERE r.verdict='pass' AND " + WEEKS_TODO + " ORDER BY c.repo_id")]
    if not rows:
        return
    weeks = activity_weeks()        # [(since, until), ...] for each full week of the window
    print("  stage 3: weekly commits of %d repos over %d weeks (%s .. %s)" % (
        len(rows), len(weeks), weeks[0][0][:10], weeks[-1][1][:10]), flush=True)
    left = 0
    for r, (status, pairs) in pmap(lambda r: (r, fetch_weeks(gh, r["node_id"], weeks)), rows):
        if status == "pending":
            left += 1               # nothing saved: the repo is tried again on the next run
            continue
        counts = [t for t, _ in pairs] if pairs else None
        bots = [b for _, b in pairs] if pairs else None
        with db:
            db.execute("UPDATE commits SET window_status=?, window_median=?, window_weeks=?, "
                       "window_bot_weeks=?, window_human_median=?, window_collected_at=? "
                       "WHERE repo_id=?",
                       (status, median_commits(counts) if counts else None, json.dumps(counts),
                        json.dumps(bots), median_commits(human_weeks(pairs)) if pairs else None,
                        now(), r["repo_id"]))
    if left:
        print("  %d repos without weekly counts yet; rerun stage3 (they are not rejected)" % left)


def total_commits(resp):
    """Commits on the default branch from GET /commits?per_page=1: the page number of
    rel="last", else the items returned. None = try again later.

    The trick: asking for one commit per page makes the number of pages equal the number of
    commits. GitHub's `Link` header gives the URL of the last page, e.g.
        <https://api.github.com/repos/o/r/commits?per_page=1&page=4821>; rel="last"
    so the total (4821 here) can be read from it with a single request."""
    if resp.status_code in (403, 404, 409, 451):     # 409: empty repository
        return 0
    if resp.status_code != 200:
        return None
    for part in (resp.headers.get("Link") or "").split(","):
        if 'rel="last"' in part:
            url = part.split(";")[0].strip(" <>")
            return int(parse_qs(urlparse(url).query)["page"][0])
    return len(resp.json())         # no "last" link: everything fits on one page (0 or 1)


def count_commits(db, gh):
    """Total commits on the default branch, for repos that do not have it yet."""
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


def contributors_of(gh, repo):
    """Network only: (status, identities) for one repo; see contributors.py."""
    status, commits = K_contrib.git_log(repo["name"])
    if status != "ok":
        return status, None
    logins = K_contrib.fetch_logins(gh, repo["node_id"], commits) if commits else {}
    if logins is None:
        return "pending", None
    ids = K_contrib.merge_identities(commits, logins)
    for i in ids:
        i["rule"] = K_contrib.bot_rule(i)
    return "ok", ids


# Repos that pass the other Stage 3 criteria and still need their contributors.
CONTRIBUTORS_TODO = ("r.verdict='pass' AND c.window_human_median >= %d AND c.total_commits >= %d "
                     "AND COALESCE(c.contributors_status,'pending')='pending'"
                     % (C.MIN_MEDIAN_WEEKLY_COMMITS, C.MIN_TOTAL_COMMITS))


def count_contributors(db, gh):
    """Human contributors (git log of the window), for repos passing the commit criteria."""
    rows = [dict(r) for r in db.execute(
        "SELECT c.repo_id, r.name, r.node_id FROM commits c JOIN repos r USING(repo_id) "
        "WHERE " + CONTRIBUTORS_TODO + " ORDER BY c.repo_id")]
    if not rows:
        return
    print("  stage 3: commit authors (git log) of %d repos" % len(rows), flush=True)
    left = 0
    for r, (status, ids) in pmap(lambda r: (r, contributors_of(gh, r)), rows):
        if status == "pending":
            left += 1
            continue
        rules = [i["rule"] for i in ids or []]
        with db:
            db.execute("DELETE FROM contributors WHERE repo_id=?", (r["repo_id"],))
            db.executemany("INSERT INTO contributors VALUES(?,?,?,?,?,?,?)", [
                (r["repo_id"], k, json.dumps(i["names"]), json.dumps(i["emails"]),
                 json.dumps(i["logins"]), i["n_commits"], i["rule"]) for k, i in enumerate(ids or [])])
            db.execute("UPDATE commits SET contributors_status=?, human_contributors=?, "
                       "review_contributors=? WHERE repo_id=?",
                       (status, rules.count(None), rules.count("name_pattern"), r["repo_id"]))
    if left:
        print("  %d repos without commit authors yet; rerun stage3" % left)


def store(db, r, resp):
    """Save GitHub's last-52-weeks statistics for one repo (reference only).

    A 200 answer with 52 weeks of data is 'ok'. Other answers that will not change are
    recorded as 'no_data' or 'gone'. Anything else (most often 202, "still computing")
    leaves the repo 'pending' so the next pass asks again."""
    status, med, weeks = "pending", None, None
    if resp.status_code == 200:
        body = resp.json()
        if isinstance(body, list) and len(body) == 52:
            weeks = [w["total"] for w in body]
            status, med = "ok", median_commits(weeks)
        else:
            status = "no_data"
    elif resp.status_code in (204, 409, 422):           # no content / empty repo / too big
        status = "no_data"
    elif resp.status_code in (403, 404, 451):           # forbidden / not found / blocked
        status = "gone"
    if status != "pending":
        with db:
            db.execute("UPDATE commits SET status=?, median=?, weeks=?, collected_at=? "
                       "WHERE repo_id=?", (status, med, json.dumps(weeks), now(), r["repo_id"]))
