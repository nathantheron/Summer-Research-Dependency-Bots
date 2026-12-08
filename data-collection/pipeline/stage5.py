"""Stage 5: how many independently sampled bot repos does Stage 1 contain?"""
import random
from datetime import datetime, timedelta

from . import config as C
from .classify import wilson
from .github import GraphQLError
from .stage4 import write


def windows():
    """Same random days for both bots; one random time slot per day. Search returns only
    part of a day's bot PRs, so a random slot avoids always taking the same hours."""
    rng = random.Random(C.SEED)
    first = datetime.strptime(C.START, "%Y-%m-%dT%H:%M:%SZ")
    days = (datetime.strptime(C.END_EXCLUSIVE, "%Y-%m-%dT%H:%M:%SZ") - first).days
    for d in sorted(rng.sample(range(days), C.RECALL_DAYS)):
        t = first + timedelta(days=d, minutes=rng.randrange(1440 - C.RECALL_WINDOW_MINUTES))
        yield t, t + timedelta(minutes=C.RECALL_WINDOW_MINUTES)


def repo_ids(gh, names):
    out = {}

    def fetch(chunk):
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
    all_ids = {r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates")}
    if not all_ids:
        raise SystemExit("No candidates: run stage1 first.")
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    sample = []
    for bot in C.BOTS:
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
            names |= {i["repository_url"].split("/repos/", 1)[1] for i in body["items"]}
        ids = repo_ids(gh, sorted(names))
        same_bot = {r[0] for r in db.execute(
            "SELECT DISTINCT repo_id FROM candidates WHERE actor=?", (C.BOTS[bot],))}
        uniq = sorted(set(ids.values()))
        hit = sum(i in all_ids for i in uniq)
        lo, hi = wilson(hit, len(uniq))
        print("%s: %d repos sampled (%d without an id), recall %s [95%% CI %s]" % (
            bot, len(uniq), len(names) - len(ids),
            "%.1f%%" % (100 * hit / len(uniq)) if uniq else "n/a",
            "%.1f-%.1f%%" % (100 * lo, 100 * hi) if uniq else "n/a"))
        sample += [{"bot": bot, "repo_id": i, "in_stage1": int(i in all_ids),
                    "in_stage1_same_bot": int(i in same_bot)} for i in uniq]
    write("recall_sample.csv", ["bot", "repo_id", "in_stage1", "in_stage1_same_bot"], sample)
