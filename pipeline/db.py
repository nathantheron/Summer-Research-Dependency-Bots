"""SQLite state: every stage is resumable and records what it could not resolve."""
import json
import sqlite3
from datetime import datetime, timezone

from . import config as C

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS candidates(
  repo_id INTEGER, repo_name TEXT, actor TEXT, n_events INTEGER,
  PRIMARY KEY(repo_id, repo_name, actor));
-- status: pending | needs_id (name reused) | not_found | done | gone | unresolved
CREATE TABLE IF NOT EXISTS repos(
  repo_id INTEGER PRIMARY KEY, lookup_name TEXT, status TEXT DEFAULT 'pending',
  by_id INTEGER DEFAULT 0, node_id TEXT, name TEXT, is_fork INT, is_archived INT,
  stars INT, primary_language TEXT, languages TEXT, total_bytes INT,
  description TEXT, ecosystem TEXT, language_share REAL, verdict TEXT,
  collected_at TEXT, created_at TEXT, last_commit_at TEXT);
-- Stage 3. status / median / weeks: GitHub's last-52-weeks statistics at collection time
-- (kept for reference, not a criterion). window_*: weekly counts over the study window
-- (classify.activity_weeks): window_weeks all commits, window_bot_weeks commits by bots
-- (config.BOT_COMMIT_EMAILS); window_human_median, the median of their difference, is the
-- activity criterion. Both statuses: pending | ok | no_data | gone.
-- Human contributors (contributors.py): contributors_status pending | ok | gone;
-- human_contributors = identities no bot rule applies to; review_contributors = identities
-- only flagged by the name pattern (bot or human after manual review).
CREATE TABLE IF NOT EXISTS commits(
  repo_id INTEGER PRIMARY KEY, status TEXT, median REAL, weeks TEXT, collected_at TEXT,
  total_commits INT);
-- One row per merged commit identity of a repo (commits authored in the window).
-- rule: bot_account | login_suffix | known_account | name_pattern (manual check) | NULL (human)
CREATE TABLE IF NOT EXISTS contributors(
  repo_id INT, idx INT, names TEXT, emails TEXT, logins TEXT, n_commits INT, rule TEXT,
  PRIMARY KEY(repo_id, idx));
CREATE TABLE IF NOT EXISTS scans(
  repo_id INTEGER PRIMARY KEY, status TEXT, collected_at TEXT);
-- Bot PRs opened in the window, in any state (state: OPEN | CLOSED | MERGED).
CREATE TABLE IF NOT EXISTS bot_prs(
  repo_id INT, pr_number INT, node_id TEXT, bot TEXT, state TEXT, created_at TEXT,
  merged_at TEXT, closed_at TEXT, url TEXT, head_ref TEXT, base_ref TEXT, title TEXT,
  body TEXT, labels TEXT, segment TEXT, ecosystem TEXT, files TEXT, files_ok INT,
  collected_at TEXT, PRIMARY KEY(repo_id, pr_number));
-- GitHub Advisory Database answers, key = ecosystem|package|version; value = JSON list.
CREATE TABLE IF NOT EXISTS advisories(key TEXT PRIMARY KEY, value TEXT, fetched_at TEXT);
-- Security step: one row per bot PR of a final repo, and one per (PR, advisory) pair.
CREATE TABLE IF NOT EXISTS pr_security(
  repo_id INT, pr_number INT, n_updates INT, advisory_ecosystems TEXT,
  unmapped_ecosystem TEXT, bot_security_marker INT, cve_ids_in_body TEXT,
  ghsa_ids_in_body TEXT, body_truncated INT, n_pairs INT, n_counted_pairs INT,
  is_security_pr INT, PRIMARY KEY(repo_id, pr_number));
CREATE TABLE IF NOT EXISTS security_pairs(
  repo_id INT, pr_number INT, ecosystem TEXT, package TEXT, old_version TEXT,
  new_version TEXT, ecosystem_source TEXT, ghsa_id TEXT, cve_id TEXT, severity TEXT,
  advisory_summary TEXT, advisory_published_at TEXT, advisory_github_reviewed_at TEXT,
  advisory_nvd_published_at TEXT, advisory_withdrawn_at TEXT, first_patched_versions TEXT,
  published_before_pr INT, counted INT, advisory_id_in_body INT);
"""


def migrate(db):
    """Stage 4 used to keep only merged PRs (windowed by mergedAt) and no PR text. A database
    from then keeps those rows as bot_prs_merged_only / scans_merged_only and Stage 4 runs
    again; stages 1-3 are unaffected."""
    cols = [r[1] for r in db.execute("PRAGMA table_info(bot_prs)")]
    if cols and "body" not in cols:
        with db:
            db.execute("ALTER TABLE bot_prs RENAME TO bot_prs_merged_only")
            db.execute("ALTER TABLE scans RENAME TO scans_merged_only")
            db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)",
                       ("migrated:any_state_prs", now()))
        print("Stage 4 results from the merged-only definition were kept as "
              "bot_prs_merged_only / scans_merged_only; run stage4 (or quick) again.")


ADDED_COLUMNS = (("repos", "created_at", "TEXT"), ("repos", "last_commit_at", "TEXT"),
                 ("commits", "total_commits", "INT"),
                 ("commits", "window_status", "TEXT"), ("commits", "window_median", "REAL"),
                 ("commits", "window_weeks", "TEXT"), ("commits", "window_collected_at", "TEXT"),
                 ("commits", "window_bot_weeks", "TEXT"), ("commits", "window_human_median", "REAL"),
                 ("commits", "human_contributors", "INT"), ("commits", "review_contributors", "INT"),
                 ("commits", "contributors_status", "TEXT"))


def add_columns(db):
    """Columns added after the first runs (criteria: created, last commit, total commits,
    activity over the study window, normal commits, human contributors)."""
    for table, col, typ in ADDED_COLUMNS:
        if col not in [r[1] for r in db.execute("PRAGMA table_info(%s)" % table)]:
            db.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, typ))
    db.commit()


def connect(path=None):
    path = path or C.DATA / "state.db"
    if path != ":memory:":
        C.DATA.mkdir(exist_ok=True)
    # Wait up to 60 s for a lock instead of 5, and use write-ahead logging, so that reading
    # state.db elsewhere (the notebook, analysis scripts) never makes a running stage fail
    # with "database is locked".
    db = sqlite3.connect(str(path), timeout=60)
    if path != ":memory:":
        db.execute("PRAGMA journal_mode=WAL")
    db.row_factory = sqlite3.Row
    db.execute("CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")
    migrate(db)
    db.executescript(SCHEMA)
    add_columns(db)
    return db


def window():
    return "%s..%s" % (C.START, C.END_EXCLUSIVE)


def recorded_window(db):
    """The window a state.db was collected for: meta 'window', else (databases from before it
    was recorded) START..END_EXCLUSIVE of the latest run recorded in meta; None if unknown."""
    stored = get_meta(db, "window")
    if stored:
        return stored
    latest = None
    for key, value in db.execute("SELECT key, value FROM meta WHERE key LIKE 'run:%'"):
        when = key.split(":", 2)[-1]
        config = json.loads(value).get("config", {})
        if "START" in config and "END_EXCLUSIVE" in config and (latest is None or when > latest[0]):
            latest = (when, "%s..%s" % (config["START"].strip("'\""),
                                        config["END_EXCLUSIVE"].strip("'\"")))
    return latest[1] if latest else None


def check_window(db):
    """A state.db holds PRs of one window only: refuse to run on one collected for another
    (its repos would keep their old PRs and counts while new repos got the new window)."""
    stored = recorded_window(db)
    if stored is None:
        set_meta(db, "window", window())
    elif stored != window():
        raise SystemExit(
            "%s was collected for PRs opened %s, but config.py now says %s.\n"
            "Use the data folder made for this window (config.DATA_FOLDER, or PIPELINE_DATA=<folder>), "
            "or check out the commit that collected it." % (C.DATA / "state.db", stored, window()))
    elif get_meta(db, "window") is None:
        set_meta(db, "window", stored)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_meta(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))


def get_meta(db, key):
    r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None
