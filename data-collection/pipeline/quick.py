"""Time-boxed run: random candidates, same criteria, hard stop.

Candidates are taken in one seeded random order, in chunks, so the repos processed are a
simple random sample. Running it again continues along the same order (a larger sample)."""
import random
import time

from . import config as C
from . import stage1, stage2, stage3, stage4, stage5, stage6
from .db import get_meta, set_meta
from .github import Deadline, GitHub


def next_chunk(db, order):
    pos = db.execute("SELECT COUNT(*) FROM repos").fetchone()[0]
    chunk = order[pos:pos + C.QUICK_CHUNK]
    with db:
        for i in chunk:
            name = db.execute("SELECT repo_name FROM candidates WHERE repo_id=? GROUP BY 1 "
                              "ORDER BY SUM(n_events) DESC, repo_name LIMIT 1", (i,)).fetchone()[0]
            db.execute("INSERT INTO repos(repo_id, lookup_name) VALUES(?,?)", (i, name))
    return len(chunk)


def check_not_found(db, gh):
    """Quick mode skips the id fallback for names that no longer exist. Measure the loss."""
    ids = [r[0] for r in db.execute("SELECT repo_id FROM repos WHERE status='not_found' "
                                    "ORDER BY repo_id")]
    ids = random.Random(C.SEED).sample(ids, min(C.QUICK_ID_CHECK, len(ids)))
    alive = sum(gh.rest("/repositories/%d" % i).status_code == 200 for i in ids)
    print("Skipped id fallback: %d of %d checked missing names still exist under their id"
          % (alive, len(ids)))


def run(db, minutes, gh=None, ask=input, tty=None):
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

    end = clock["start"] + 60 * minutes - 60            # 1 min left for writing files
    recall = not (C.DATA / "recall_sample.csv").exists()
    main_end = end - (300 if recall else 0)
    order = [r[0] for r in db.execute("SELECT DISTINCT repo_id FROM candidates ORDER BY 1")]
    random.Random(C.SEED).shuffle(order)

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
            if not next_chunk(db, order):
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
    if (C.DATA / "manual_check.csv").exists():
        print("data/manual_check.csv kept; it does not cover newly added repos.")
    elif any(True for _ in stage4.final_repos(db)):
        stage6.run(db)

    n = db.execute("SELECT COUNT(*) FROM repos WHERE status != 'pending'").fetchone()[0]
    open_ = stage4.unfinished(db)
    print("Sample: %d of %d candidates looked up, in %.1f min" % (
        n, len(order), (time.time() - clock["start"]) / 60))
    print("Repos not fully checked: %d%s" % (
        open_, "" if complete and not open_ else
        "\n  Slow (often large) repos are over-represented among these. Run 'quick' again "
        "to finish them before analysing."))
