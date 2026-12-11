"""Per-bot random samples for quick mode (`quick --per-bot N`).

Each bot gets its own random order: quick mode's seeded shuffle of all Stage 1 candidates,
keeping only the repos where that bot opened PRs (candidates.actor). Filtering a random order
leaves a random order, so the first k repos of a bot's order are a simple random sample of
that bot's candidates. Quick mode draws from each bot's order until that bot's group
(dependabot_only / renovate_only final repos) reaches N.

A bot's *sample* is every repo before its cursor (meta per_bot_cursor:<bot>) in its order.
Repos drawn for the other bot that lie beyond this bot's cursor are not in this bot's sample
until its cursor reaches them, so neither sample is tilted towards repos that use both bots.

Repos processed by earlier uniform quick runs are a prefix of the shuffle, so they are also a
prefix of each bot's order and stay in the samples.
"""
import random
from itertools import zip_longest

from . import config as C
from .db import get_meta

CURSOR = "per_bot_cursor:%s"


def shuffled_candidates(db):
    """Quick mode's random order of all candidate repo ids."""
    order = [r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates ORDER BY 1")]
    random.Random(C.SEED).shuffle(order)
    return order


def bot_orders(db, order=None):
    """{bot: that bot's candidates, in quick mode's random order}."""
    order = shuffled_candidates(db) if order is None else order
    pools = {b: {r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates WHERE actor=?",
                                          (login,))}
             for b, login in C.BOTS.items()}
    return {b: [i for i in order if i in pools[b]] for b in C.BOTS}


def active(db):
    return get_meta(db, CURSOR % next(iter(C.BOTS))) is not None


def cursors(db):
    return {b: int(get_meta(db, CURSOR % b) or 0) for b in C.BOTS}


def start(db, order, orders):
    """First per-bot run: set each cursor past the repos earlier quick runs processed."""
    if active(db):
        return
    done = {r[0] for r in db.execute("SELECT repo_id FROM repos")}
    if set(order[:len(done)]) != done:
        raise SystemExit("The repos in data/state.db are not the start of quick mode's random "
                         "order, so per-bot sampling cannot build on them.")
    with db:
        for b in C.BOTS:
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                       (CURSOR % b, str(sum(1 for i in orders[b] if i in done))))


def draw(db, orders, bots, k):
    """The next k unprocessed repos, split between `bots`, and the advanced cursors.
    Repos already processed (drawn for the other bot) are passed over but counted by the
    cursor, so they join this bot's sample too."""
    done = {r[0] for r in db.execute("SELECT repo_id FROM repos")}
    cur, new = cursors(db), []
    for n, b in enumerate(bots):
        want = k // len(bots) + (1 if n < k % len(bots) else 0)
        got = 0
        while got < want and cur[b] < len(orders[b]):
            i = orders[b][cur[b]]
            cur[b] += 1
            if i not in done:
                done.add(i)
                new.append(i)
                got += 1
    return new, cur


def exhausted(db, orders, bots):
    """True if every candidate of every bot in `bots` has been drawn."""
    cur = cursors(db)
    return all(cur[b] >= len(orders[b]) for b in bots)


def samples(db, orders):
    """{bot: {repo_id: 1-based position in the bot's order}} for each bot's sample so far."""
    cur = cursors(db)
    return {b: {i: k + 1 for k, i in enumerate(orders[b][:cur[b]])} for b in C.BOTS}


def group_counts(final, samp):
    """{bot: final repos labelled <bot>_only that are in that bot's sample}."""
    return {b: sum(1 for f in final if f["bot"] == b + "_only" and f["repo_id"] in samp[b])
            for b in C.BOTS}


def annotate(db, final, orders=None):
    """Add in_sample / sample_position to final_repos rows (only in per-bot mode).
    A <bot>_only repo is in_sample if it is in that bot's sample; a 'both' repo if it is in
    either. Taking a group's in_sample repos by sample_position gives its first N at random."""
    if not active(db):
        return final
    samp = samples(db, orders or bot_orders(db))
    for f in final:
        if f["bot"].endswith("_only"):
            b = f["bot"][:-len("_only")]
            f["in_sample"] = f["repo_id"] in samp[b]
            f["sample_position"] = samp[b].get(f["repo_id"])
        else:
            f["in_sample"] = any(f["repo_id"] in samp[b] for b in C.BOTS)
    return final


def priority(final):
    """In-sample single-bot repos first, alternating between the bots in sample order, then
    the rest. An interrupted security run then covers the first repos of both groups."""
    ranked = [sorted((f for f in final if f.get("in_sample") and f["bot"] == b + "_only"),
                     key=lambda f: f["sample_position"]) for b in C.BOTS]
    first = [f for pair in zip_longest(*ranked) for f in pair if f]
    ids = {f["repo_id"] for f in first}
    return first + [f for f in final if f["repo_id"] not in ids]
