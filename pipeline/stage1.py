"""Stage 1: candidate discovery from GH Archive, gated on a typed confirmation.

What this stage does
--------------------
GH Archive (https://www.gharchive.org) records every public GitHub event. Google hosts a
copy in BigQuery, with one table per month (githubarchive.month.YYYYMM). This stage runs one
BigQuery query over those monthly tables to find every repository where Dependabot or
Renovate opened at least one pull request between FIRST_MONTH and LAST_MONTH (config.py).

Each repo found is a *candidate*: later stages check whether it meets the study's criteria.

Input:  nothing (this is the first stage).
Output: rows in the `candidates` table, one per (repo id, repo name, bot), with the number of
        PR events. A repo can appear more than once if it was renamed during the window, or
        if both bots were active in it.

Why the confirmation step
-------------------------
BigQuery bills by the number of bytes a query scans, and GH Archive is large. Before running
for real, this stage does a free "dry run" that reports how much the query would scan and
roughly what it would cost. It only runs the query after the user types 'yes' in a terminal,
and it caps the bytes billed so the query cannot cost more than the dry run said.
"""
import sys

from . import config as C
from .db import now, set_meta

# The BigQuery query. `githubarchive.month.*` is a wildcard over every monthly table, and
# _TABLE_SUFFIX is the part the * matched (e.g. '202401'), so the BETWEEN line limits the
# query to the study's months. It counts PullRequestEvents (opened, closed, reopened, ...)
# made by either bot account, grouped by repo and bot.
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
    """Every month from FIRST_MONTH to LAST_MONTH inclusive, as 'YYYYMM' strings.

    Example: FIRST_MONTH='202311', LAST_MONTH='202402' gives
    ['202311', '202312', '202401', '202402'].
    The strings are always six zero-padded digits, so comparing them as text gives the same
    order as comparing them as dates."""
    y, m = int(C.FIRST_MONTH[:4]), int(C.FIRST_MONTH[4:])     # '202401' -> 2024, 1
    out = []
    while "%04d%02d" % (y, m) <= C.LAST_MONTH:
        out.append("%04d%02d" % (y, m))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)          # December rolls over to January
    return out


def run(db, client=None, ask=input, tty=None):
    """Run Stage 1. `client`, `ask` and `tty` can be replaced in tests so that no real
    BigQuery query is made and no one has to type at a keyboard."""
    from google.cloud import bigquery   # imported here so other stages work without it
    # Stage 1 runs only once per database. Rerunning it would duplicate the candidates.
    if db.execute("SELECT 1 FROM candidates LIMIT 1").fetchone():
        raise SystemExit("Candidates already loaded; move data/state.db away to redo Stage 1.")
    client = client or bigquery.Client()

    # A wildcard query silently skips monthly tables that do not exist yet.
    # So check first that GH Archive has a table for every month the study needs.
    have = {t.table_id for t in client.list_tables("githubarchive.month")}
    missing = [m for m in expected_months() if m not in have]
    if missing:
        raise SystemExit("GH Archive has no monthly table for %s. Not querying: the result "
                         "would silently omit those months." % ", ".join(missing))
    # Show the row counts of the last three months. If the newest month is much smaller than
    # the others, GH Archive is probably still loading it and the data would be incomplete.
    for m in expected_months()[-3:]:
        print("  month %s: %s rows" % (m, "{:,}".format(
            client.get_table("githubarchive.month." + m).num_rows)))
    print("  (a last month far smaller than the others is still being loaded)")

    # Dry run: BigQuery works out how many bytes the query would scan, without running it
    # and without charging anything.
    dry = client.query(SQL, job_config=bigquery.QueryJobConfig(
        dry_run=True, use_query_cache=False))
    nbytes = dry.total_bytes_processed
    # Billing cap for the real query: the dry run's estimate plus 5% headroom. If the real
    # query would scan more than this, BigQuery refuses to run it instead of charging more.
    cap = int(nbytes * 1.05) + 1
    print(SQL)
    print("Dry run: {:,} bytes ({:.1f} GiB), at most ~${:.2f} on demand before any free "
          "tier".format(nbytes, nbytes / 2 ** 30, nbytes / 2 ** 40 * C.USD_PER_TIB))
    print("maximum_bytes_billed = {:,}".format(cap))
    # Safety limits: never above the hard maximum in config.py, and never without a person
    # typing 'yes' in a terminal (so a script or a background job only gets the dry run).
    if cap > C.HARD_MAX_BYTES:
        raise SystemExit("Above HARD_MAX_BYTES; not running.")
    if not (sys.stdin.isatty() if tty is None else tty):
        raise SystemExit("Dry run only: run in a terminal to confirm.")
    if ask("Run this query? Type 'yes': ").strip() != "yes":
        raise SystemExit("Not run.")

    # The real (billed) query.
    job = client.query(SQL, job_config=bigquery.QueryJobConfig(maximum_bytes_billed=cap))
    with db:          # all-or-nothing: an interrupted download leaves no candidates
        db.executemany(
            "INSERT INTO candidates VALUES(?,?,?,?)",
            ((r["repo_id"], r["repo_name"], r["actor"], r["n_events"])
             for r in job.result(page_size=50000)        # results are downloaded in pages
             if r["repo_id"] is not None and r["repo_name"]))   # skip rows with no repo
    # Record which BigQuery job produced the candidates, and when, for reproducibility.
    set_meta(db, "stage1", "job=%s bytes=%s at=%s" % (job.job_id, job.total_bytes_processed, now()))
    print("Candidates: %s distinct repos" % "{:,}".format(
        db.execute("SELECT COUNT(DISTINCT repo_id) FROM candidates").fetchone()[0]))
