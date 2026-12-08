"""SQLite state: every stage is resumable and records what it could not resolve."""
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
  collected_at TEXT);
-- status: pending | ok | no_data | gone
CREATE TABLE IF NOT EXISTS commits(
  repo_id INTEGER PRIMARY KEY, status TEXT, median REAL, weeks TEXT, collected_at TEXT);
CREATE TABLE IF NOT EXISTS scans(
  repo_id INTEGER PRIMARY KEY, status TEXT, collected_at TEXT);
CREATE TABLE IF NOT EXISTS bot_prs(
  repo_id INT, pr_number INT, node_id TEXT, bot TEXT, created_at TEXT, merged_at TEXT,
  head_ref TEXT, title TEXT, segment TEXT, ecosystem TEXT, files TEXT, files_ok INT,
  PRIMARY KEY(repo_id, pr_number));
"""


def connect(path=None):
    path = path or C.DATA / "state.db"
    if path != ":memory:":
        C.DATA.mkdir(exist_ok=True)
    db = sqlite3.connect(str(path))
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    return db


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def set_meta(db, key, value):
    with db:
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, str(value)))


def get_meta(db, key):
    r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return r[0] if r else None
