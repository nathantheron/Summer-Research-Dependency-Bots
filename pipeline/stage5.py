"""Stage 5: how many independently sampled bot repos does Stage 1 contain?

What this stage does
--------------------
Measures the *recall* of Stage 1: of all the repos where the bots really were active, what
fraction did GH Archive find? If GH Archive missed many, the study's dataset would be
incomplete.

To check, it builds a second, independent sample of bot repos from a different source,
GitHub's search API:
1. Pick RECALL_DAYS random days in the study window, and a random RECALL_WINDOW_MINUTES-long
   slot on each day (see `windows`).
2. For each bot, search for public PRs it opened in those slots and note their repos.
3. Count how many of those repos are among the Stage 1 candidates.

recall = (sampled repos that Stage 1 found) / (sampled repos), reported with a 95%
confidence interval (Wilson score interval, classify.wilson).

Input:  the `candidates` table (Stage 1).
Output: recall_sample.csv, one row per sampled repo, and the recall printed for each bot.
"""
import random
from datetime import datetime, timedelta

from . import config as C
from .classify import wilson
from .github import GraphQLError
from .stage4 import write


def windows():
    """Same random days for both bots; one random time slot per day. Search returns only
    part of a day's bot PRs, so a random slot avoids always taking the same hours.

    Yields (start, end) datetimes. Uses a fixed seed (config.SEED), so every run picks the
    same days and slots, and the result can be reproduced."""
    rng = random.Random(C.SEED)
    first = datetime.strptime(C.START, "%Y-%m-%dT%H:%M:%SZ")
    days = (datetime.strptime(C.END_EXCLUSIVE, "%Y-%m-%dT%H:%M:%SZ") - first).days
    for d in sorted(rng.sample(range(days), C.RECALL_DAYS)):     # distinct days, in order
        # Random start minute in the day, early enough that the slot ends the same day
        # (1440 = minutes in a day).
        t = first + timedelta(days=d, minutes=rng.randrange(1440 - C.RECALL_WINDOW_MINUTES))
        yield t, t + timedelta(minutes=C.RECALL_WINDOW_MINUTES)


def repo_ids(gh, names):
    """{'owner/repo': numeric repo id} for the given names, looked up GRAPHQL_BATCH at a time.

    Search results give repo names, but Stage 1 is keyed by the numeric id (names change
    when a repo is renamed; ids do not). Names GitHub cannot find are left out. As in
    Stage 2, a batch that fails is split in half until the failing name is isolated."""
    out = {}

    def fetch(chunk):
        # Build one query with an alias per repo (r0, r1, ...), as in stage2.build_query.
        var, decl, body = {}, [], []
        for i, full in enumerate(chunk):
            var["o%d" % i], _, var["n%d" % i] = full.partition("/")
            decl.append("$o%d: String!, $n%d: String!" % (i, i))
            body.append("r%d: repository(owner: $o%d, name: $n%d) { databaseId }" % (i, i, i))
        try:
            data, _ = gh.graphql("query(%s) { %s }" % (", ".join(decl), " ".join(body)), var)
        except GraphQLError:
            if len(chunk) > 1:
                fetch(chunk[:len(chunk) // 2])
                fetch(chunk[len(chunk) // 2:])
            return
        for i, full in enumerate(chunk):
            if data.get("r%d" % i):
                out[full] = data["r%d" % i]["databaseId"]

    for i in range(0, len(names), C.GRAPHQL_BATCH):
        fetch(names[i:i + C.GRAPHQL_BATCH])
    return out


def run(db, gh):
    """Run Stage 5: sample bot repos through GitHub search and report Stage 1's recall."""
    all_ids = {r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates")}
    if not all_ids:
        raise SystemExit("No candidates: run stage1 first.")
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    sample = []
    for bot in C.BOTS:
        # 1. Repo names from search: public PRs this bot opened in each sampled time slot.
        #    Only the first 100 results of each search are read.
        names = set()
        for a, b in windows():
            q = "is:pr is:public author:app/%s created:%s..%s" % (bot, a.strftime(fmt), b.strftime(fmt))
            r = gh.rest("/search/issues", resource="search", q=q, per_page=100,
                        sort="created", order="asc")
            if r.status_code != 200:
                raise SystemExit("Search failed (%s): %s" % (r.status_code, r.text[:200]))
            body = r.json()
            if body.get("incomplete_results"):
                print("  note: incomplete search results for", q)
            # repository_url looks like https://api.github.com/repos/owner/name
            names |= {i["repository_url"].split("/repos/", 1)[1] for i in body["items"]}
        # 2. Names -> ids, so they can be compared with Stage 1's candidates.
        ids = repo_ids(gh, sorted(names))
        # Stage 1 repos where this same bot was active (a stricter match, saved in the CSV).
        same_bot = {r[0] for r in db.execute(
            "SELECT DISTINCT repo_id FROM candidates WHERE actor=?", (C.BOTS[bot],))}
        uniq = sorted(set(ids.values()))
        # 3. Recall: how many of the sampled repos Stage 1 found, with a 95% interval.
        hit = sum(i in all_ids for i in uniq)
        lo, hi = wilson(hit, len(uniq))
        print("%s: %d repos sampled (%d without an id), recall %s [95%% CI %s]" % (
            bot, len(uniq), len(names) - len(ids),
            "%.1f%%" % (100 * hit / len(uniq)) if uniq else "n/a",
            "%.1f-%.1f%%" % (100 * lo, 100 * hi) if uniq else "n/a"))
        sample += [{"bot": bot, "repo_id": i, "in_stage1": int(i in all_ids),
                    "in_stage1_same_bot": int(i in same_bot)} for i in uniq]
    write("recall_sample.csv", ["bot", "repo_id", "in_stage1", "in_stage1_same_bot"], sample)
