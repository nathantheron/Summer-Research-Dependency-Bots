"""python -m pipeline {quick,stage1..stage6,security,status,snapshot}"""
import argparse
import json
import platform
import shutil

from . import config as C
from . import db as D


def status(db):
    def q(sql, *a):
        return db.execute(sql, a).fetchone()[0]
    n = q("SELECT COUNT(DISTINCT repo_id) FROM candidates")
    print("Stage 1 candidates: %d (Stage 2 sample: %s)" % (n, D.get_meta(db, "sample") or "not started"))
    if n and not q("SELECT COUNT(*) FROM repos"):
        print("  Stage 2 name lookups: %d queries, at least %.1f h at 5,000/h if each costs 1 point"
              % (-(-n // C.GRAPHQL_BATCH), n / C.GRAPHQL_BATCH / 5000))
    for sql, title in (
            ("SELECT status, COUNT(*) FROM repos GROUP BY 1", "Stage 2 lookups"),
            ("SELECT verdict, COUNT(*) FROM repos WHERE status='done' GROUP BY 1", "Stage 2 verdicts"),
            ("SELECT status, COUNT(*) FROM commits GROUP BY 1", "Stage 3"),
            ("SELECT status, COUNT(*) FROM scans GROUP BY 1", "Stage 4 scans")):
        print(title + ":", dict(tuple(r) for r in db.execute(sql)))
    print("Passing repos by language share >=90%% / >=95%%: %d / %d" % tuple(
        q("SELECT COUNT(*) FROM repos WHERE verdict='pass' AND language_share >= ?", s)
        for s in (0.90, 0.95)))
    print("Stage 3 passing (median >= 1): %d" % q(
        "SELECT COUNT(*) FROM commits WHERE median >= ?", C.MIN_MEDIAN_WEEKLY_COMMITS))


SNAPSHOT_FILES = ("final_repos.csv", "bot_prs.csv", "security_pairs.csv")


def snapshot(name):
    """Freeze the current CSVs in data/snapshots/NAME/ so the analysis can read them while
    later runs rewrite data/."""
    dest = C.DATA / "snapshots" / name
    if dest.exists():
        raise SystemExit("%s already exists; pick another name." % dest)
    dest.mkdir(parents=True)
    for f in SNAPSHOT_FILES:
        shutil.copy2(C.DATA / f, dest / f)
    print("Copied %s to %s" % (", ".join(SNAPSHOT_FILES), dest))


def main():
    p = argparse.ArgumentParser(prog="pipeline")
    p.add_argument("command", choices=["stage%d" % i for i in range(1, 7)] +
                   ["quick", "security", "status", "snapshot"])
    p.add_argument("name", nargs="?", help="snapshot only: folder name under data/snapshots/")
    p.add_argument("--sample", type=int, help="stage2 only: random sample of N candidates "
                   "(NOT in the original design; off by default)")
    p.add_argument("--minutes", type=float, default=30, help="quick only: time limit")
    p.add_argument("--per-bot", type=int, help="quick only: sample each bot's candidates "
                   "separately until dependabot_only and renovate_only both have N final "
                   "repos. Exits with status 75 while they have not.")
    p.add_argument("--include-actions", action="store_true", help="security only: also count "
                   "GitHub Actions (CI) updates; by default only code dependencies count")
    p.add_argument("--require-cve", action="store_true",
                   help="security only: only count advisories that have a CVE ID")
    a = p.parse_args()
    if a.sample is not None and (a.command != "stage2" or a.sample < 1):
        p.error("--sample needs stage2 and a positive number")
    if a.per_bot is not None and (a.command != "quick" or a.per_bot < 1):
        p.error("--per-bot needs quick and a positive number")
    if (a.command == "snapshot") != (a.name is not None):
        p.error("a name is only used with snapshot: python -m pipeline snapshot NAME")
    if a.command == "snapshot":
        return snapshot(a.name)
    db = D.connect()
    if a.command == "status":
        return status(db)
    D.set_meta(db, "run:%s:%s" % (a.command, D.now()), json.dumps(
        {"python": platform.python_version(), "config": {
            k: repr(v) for k, v in vars(C).items() if k.isupper()}}))
    if a.command == "quick":
        from . import quick
        reached = quick.run(db, a.minutes, per_bot=a.per_bot)
        if a.per_bot and not reached:
            raise SystemExit(75)
        return
    if a.command == "stage1":
        from . import stage1
        return stage1.run(db)
    if a.command == "stage6":
        from . import stage6
        return stage6.run(db)
    from .github import GitHub
    from . import stage2, stage3, stage4, stage5
    gh = GitHub()
    if a.command == "security":
        from . import security
        return security.run(db, gh, a.include_actions, a.require_cve)
    if a.command == "stage2":
        stage2.run(db, gh, a.sample)
    else:
        {"stage3": stage3, "stage4": stage4, "stage5": stage5}[a.command].run(db, gh)
    status(db)


if __name__ == "__main__":
    main()
