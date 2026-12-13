"""Time-boxed run: random candidates, same criteria, hard stop.

Candidates are taken in one seeded random order, in chunks, so the repos processed are a
simple random sample. Running it again continues along the same order (a larger sample).

With per_bot=N, each bot's candidates are drawn in their own random order until both
dependabot_only and renovate_only have N final repos (see sampling.py)."""
import random
import time

from . import config as C
from . import sampling, stage1, stage2, stage3, stage4, stage5, stage6
from .db import get_meta, set_meta
from .github import Deadline, GitHub


def add_repos(db, ids):
    """Queue repos for Stage 2 (call inside a transaction)."""
    for i in ids:
        name = db.execute("SELECT repo_name FROM candidates WHERE repo_id=? GROUP BY 1 "
                          "ORDER BY SUM(n_events) DESC, repo_name LIMIT 1", (i,)).fetchone()[0]
        db.execute("INSERT INTO repos(repo_id, lookup_name) VALUES(?,?)", (i, name))


def next_chunk(db, order):
    pos = db.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
    chunk = order[pos:pos + C.QUICK_CHUNK]
    with db:
        add_repos(db, chunk)
    return len(chunk)


def next_chunk_per_bot(db, orders, bots):
    """Next chunk from the orders of `bots` (those still short of their target)."""
    new, cur = sampling.draw(db, orders, bots, C.QUICK_CHUNK)
    with db:
        add_repos(db, new)
        for b, c in cur.items():
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (sampling.CURSOR % b, str(c)))
    return len(new)


def short_of(db, orders, per_bot):
    """(bots still below per_bot, {bot: in-sample <bot>_only final repos})."""
    counts = sampling.group_counts(list(stage4.final_repos(db)), sampling.samples(db, orders))
    return [b for b in C.BOTS if counts[b] < per_bot], counts


def report(counts, per_bot):
    print("  per-bot sample: " + ", ".join("%s_only %d/%d" % (b, counts[b], per_bot)
                                           for b in C.BOTS), flush=True)


def check_not_found(db, gh):
    """Quick mode skips the id fallback for names that no longer exist. Measure the loss."""
    ids = [r[0] for r in db.execute("SELECT repo_id FROM repos WHERE status='not_found' "
                                    "ORDER BY repo_id")]
    ids = random.Random(C.SEED).sample(ids, min(C.QUICK_ID_CHECK, len(ids)))
    alive = sum(gh.rest("/repositories/%d" % i).status_code == 200 for i in ids)
    print("Skipped id fallback: %d of %d checked missing names still exist under their id"
          % (alive, len(ids)))


def run(db, minutes, gh=None, ask=input, tty=None, per_bot=None):
    """Returns True if per_bot is set and nothing is left to do: both groups reached it, or
    a short group's bot has no candidates left (then it keeps every repo found)."""
    gh = gh or GitHub()
    clock = {"start": time.time()}
    if not db.execute("SELECT 1 FROM candidates LIMIT 1").fetchone():
        def timed(prompt):                 # your confirmation time is not counted
            answer = ask(prompt)
            clock["start"] = time.time()
            return answer
        stage1.run(db, ask=timed, tty=tty)
    mode = get_meta(db, "sample")
    if mode not in (None, "quick"):
        raise SystemExit("data/state.db belongs to a full or --sample run; move it away first.")
    set_meta(db, "sample", "quick")
    stage2.recheck(db)                 # criteria may have changed in config.py

    end = clock["start"] + 60 * minutes - 60            # 1 min left for writing files
    recall = not stage4.find_output("recall_sample.csv")
    main_end = end - (300 if recall else 0)
    order = sampling.shuffled_candidates(db)
    orders = None
    if per_bot:
        orders = sampling.bot_orders(db, order)
        sampling.start(db, order, orders)
    elif sampling.active(db):
        raise SystemExit("data/state.db was grown with --per-bot; keep passing --per-bot N "
                         "(a uniform run would no longer be a random sample).")

    gh.deadline = main_end
    limits = gh.rest("/rate_limit").json()["resources"]
    for k in ("core", "graphql"):
        gh.remaining[k] = limits[k]["remaining"]
    times, used = [], {"core": [0], "graphql": [0]}
    complete = True
    try:
        while True:
            t, before = time.time(), dict(gh.remaining)
            if times and t + 1.3 * max(times) > main_end - 150:
                break                      # 150 s kept for stats still being computed
            if any(before[k] < 1.3 * max(used[k]) + 300 for k in used):
                print("  stopping: hourly GitHub quota nearly used")
                break
            if per_bot:
                short, counts = short_of(db, orders, per_bot)
                report(counts, per_bot)
                if not short:
                    break
                if not next_chunk_per_bot(db, orders, short):
                    print("  no candidates left for: %s" % ", ".join(short))
                    break
            elif not next_chunk(db, order):
                break
            stage2.by_name(db, gh)
            stage2.by_id(db, gh, ("needs_id",))
            stage3.run(db, gh, rounds=1)   # repos answering 202 are retried with the next chunk
            stage4.scan_all(db, gh)
            times.append(time.time() - t)
            for k in used:
                used[k].append(max(0, before[k] - gh.remaining[k]))
            print("  chunk done in %.0fs" % times[-1], flush=True)
        stage3.run(db, gh, rounds=4)
        stage4.scan_all(db, gh)
        check_not_found(db, gh)
    except Deadline:
        complete = False
        print("  time limit reached")
    gh.deadline = end
    if recall:
        try:
            stage5.run(db, gh)
        except Deadline:
            print("Recall check did not finish; run stage5 separately.")
    stage4.export(db)
    if stage4.find_output("manual_check.csv"):
        print("%s kept; it does not cover newly added repos." % stage4.find_output("manual_check.csv"))
    elif any(True for _ in stage4.final_repos(db)):
        stage6.run(db)

    reached = None
    if per_bot:
        short, counts = short_of(db, orders, per_bot)
        report(counts, per_bot)
        out = short and sampling.exhausted(db, orders, short)
        reached = not short or out
        if out:
            print("Every candidate of %s has been checked; that group keeps all %s repos found."
                  % (", ".join(short), ", ".join(str(counts[b]) for b in short)))
        print("Done." if reached else
              "Not there yet: run 'quick --per-bot %d' again to continue." % per_bot)
    n = db.execute("SELECT COUNT(*) FROM repos WHERE status != 'pending'").fetchone()[0]
    open_ = stage4.unfinished(db)
    print("Sample: %d of %d candidates looked up, in %.1f min" % (
        n, len(order), (time.time() - clock["start"]) / 60))
    print("Repos not fully checked: %d%s" % (
        open_, "" if complete and not open_ else
        "\n  Slow (often large) repos are over-represented among these. Run 'quick' again "
        "to finish them before analysing."))
    return reached
