"""Stage 1: candidate discovery from GH Archive, gated on a typed confirmation."""
import sys

from . import config as C
from .db import now, set_meta

SQL = """
SELECT repo.id AS repo_id, repo.name AS repo_name, actor.login AS actor,
       COUNT(*) AS n_events
FROM `githubarchive.month.*`
WHERE _TABLE_SUFFIX BETWEEN '{0}' AND '{1}'
  AND type = 'PullRequestEvent'
  AND actor.login IN ('dependabot[bot]', 'renovate[bot]')
GROUP BY repo_id, repo_name, actor
""".format(C.FIRST_MONTH, C.LAST_MONTH)


def expected_months():
    y, m = int(C.FIRST_MONTH[:4]), int(C.FIRST_MONTH[4:])
    out = []
    while "%04d%02d" % (y, m) <= C.LAST_MONTH:
        out.append("%04d%02d" % (y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def run(db, client=None, ask=input, tty=None):
    from google.cloud import bigquery
    if db.execute("SELECT 1 FROM candidates LIMIT 1").fetchone():
        raise SystemExit("Candidates already loaded; move data/state.db away to redo Stage 1.")
    client = client or bigquery.Client()

    # A wildcard query silently skips monthly tables that do not exist yet.
    have = {t.table_id for t in client.list_tables("githubarchive.month")}
    missing = [m for m in expected_months() if m not in have]
    if missing:
        raise SystemExit("GH Archive has no monthly table for %s. Not querying: the result "
                         "would silently omit those months." % ", ".join(missing))
    for m in expected_months()[-3:]:
        print("  month %s: %s rows" % (m, "{:,}".format(
            client.get_table("githubarchive.month." + m).num_rows)))
    print("  (a last month far smaller than the others is still being loaded)")

    dry = client.query(SQL, job_config=bigquery.QueryJobConfig(
        dry_run=True, use_query_cache=False))
    nbytes = dry.total_bytes_processed
    cap = int(nbytes * 1.05) + 1
    print(SQL)
    print("Dry run: {:,} bytes ({:.1f} GiB), at most ~${:.2f} on demand before any free "
          "tier".format(nbytes, nbytes / 2 ** 30, nbytes / 2 ** 40 * C.USD_PER_TIB))
    print("maximum_bytes_billed = {:,}".format(cap))
    if cap > C.HARD_MAX_BYTES:
        raise SystemExit("Above HARD_MAX_BYTES; not running.")
    if not (sys.stdin.isatty() if tty is None else tty):
        raise SystemExit("Dry run only: run in a terminal to confirm.")
    if ask("Run this query? Type 'yes': ").strip() != "yes":
        raise SystemExit("Not run.")

    job = client.query(SQL, job_config=bigquery.QueryJobConfig(maximum_bytes_billed=cap))
    with db:          # all-or-nothing: an interrupted download leaves no candidates
        db.executemany(
            "INSERT INTO candidates VALUES(?,?,?,?)",
            ((r["repo_id"], r["repo_name"], r["actor"], r["n_events"])
             for r in job.result(page_size=50000)
             if r["repo_id"] is not None and r["repo_name"]))
    set_meta(db, "stage1", "job=%s bytes=%s at=%s" % (job.job_id, job.total_bytes_processed, now()))
    print("Candidates: %s distinct repos" % "{:,}".format(
        db.execute("SELECT COUNT(DISTINCT repo_id) FROM candidates").fetchone()[0]))
