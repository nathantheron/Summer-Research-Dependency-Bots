"""python -m pipeline {quick,stage1..stage6,security,status,snapshot}"""
import argparse
import json
import platform
import shutil
import sys
import time

from . import config as C
from . import db as D


def status(db):
    def q(sql, *a):
        return db.execute(sql, a).fetchone()[0]
    print("Data folder: %s (PRs opened %s; this state.db: %s)" % (
        C.DATA, D.window(), D.recorded_window(db) or "nothing collected yet"))
    n = q("SELECT COUNT(DISTINCT repo_id) FROM candidates")
    print("Stage 1 candidates: %d (Stage 2 sample: %s)" % (n, D.get_meta(db, "sample") or "not started"))
    if n and not q("SELECT COUNT(*) FROM repos"):
        print("  Stage 2 name lookups: %d queries, at least %.1f h at 5,000/h if each costs 1 point"
              % (-(-n // C.GRAPHQL_BATCH), n / C.GRAPHQL_BATCH / 5000))
    for sql, title in (
            ("SELECT status, COUNT(*) FROM repos GROUP BY 1", "Stage 2 lookups"),
            ("SELECT verdict, COUNT(*) FROM repos WHERE status='done' GROUP BY 1", "Stage 2 verdicts"),
            ("SELECT COALESCE(window_status,'pending'), COUNT(*) FROM commits GROUP BY 1",
             "Stage 3 weekly commits over the window"),
            ("SELECT COALESCE(contributors_status,'pending'), COUNT(*) FROM commits GROUP BY 1",
             "Stage 3 human contributors"),
            ("SELECT status, COUNT(*) FROM commits GROUP BY 1",
             "Stage 3 last-52-weeks stats (reference)"),
            ("SELECT status, COUNT(*) FROM scans GROUP BY 1", "Stage 4 scans")):
        print(title + ":", dict(tuple(r) for r in db.execute(sql)))
    print("Stage 3 median weekly normal commits >= %d: %d; total commits >= %d: %d; "
          "human contributors >= %d (before manual review): %d" % (
              C.MIN_MEDIAN_WEEKLY_COMMITS,
              q("SELECT COUNT(*) FROM commits WHERE window_human_median >= ?",
                C.MIN_MEDIAN_WEEKLY_COMMITS),
              C.MIN_TOTAL_COMMITS,
              q("SELECT COUNT(*) FROM commits WHERE total_commits >= ?", C.MIN_TOTAL_COMMITS),
              C.MIN_HUMAN_CONTRIBUTORS,
              q("SELECT COUNT(*) FROM commits WHERE human_contributors >= ?",
                C.MIN_HUMAN_CONTRIBUTORS)))


SNAPSHOT_FILES = ("final_repos.csv", "bot_prs.csv", "security_pairs.csv")


def snapshot(name):
    """Copy the newest CSVs (from the latest run folders) to data/snapshots/NAME/ under a
    name of your choosing."""
    from .stage4 import find_output
    dest = C.DATA / "snapshots" / name
    if dest.exists():
        raise SystemExit("%s already exists; pick another name." % dest)
    dest.mkdir(parents=True)
    for f in SNAPSHOT_FILES:
        shutil.copy2(find_output(f), dest / f)
        print("Copied %s to %s" % (find_output(f), dest / f))


# Commands that write CSVs. Each run gets its own folder, so no run overwrites another.
WRITES = ("quick", "stage4", "stage5", "stage6", "security")


class Tee:
    """Writes to the console and to the run's log file."""
    def __init__(self, *streams):
        self.streams = streams

    def write(self, s):
        for st in self.streams:
            st.write(s)

    def flush(self):
        for st in self.streams:
            st.flush()

    def __getattr__(self, name):          # isatty, encoding, ... come from the console
        return getattr(self.streams[0], name)


def start_run_folder(command, args):
    """data/runs/<UTC time>_<command>/ with run.json; everything printed also goes to run.log."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    folder = C.DATA / C.RUNS / ("%s_%s" % (stamp, command))
    n = 1
    while folder.exists():
        n += 1
        folder = C.DATA / C.RUNS / ("%s_%s_%d" % (stamp, command, n))
    folder.mkdir(parents=True)
    C.OUT = folder
    (folder / "run.json").write_text(json.dumps(
        {"command": command, "arguments": {k: v for k, v in args.items() if k != "command"},
         "started_at": D.now(), "python": platform.python_version()}, indent=2))
    log = open(folder / "run.log", "a", encoding="utf-8", buffering=1)
    sys.stdout, sys.stderr = Tee(sys.stdout, log), Tee(sys.stderr, log)
    print("Writing this run's files to %s" % folder)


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
    D.check_window(db)
    if a.command in WRITES:
        start_run_folder(a.command, vars(a))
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
