#!/usr/bin/env python3
"""
find_bot_repos.py: find GitHub repos that merged Dependabot or Renovate PRs
===========================================================================

Builds two random samples for a Mining Software Repositories study, starting from a
SEART-GHS export:

* ``--target`` (default 500) repos that merged at least one Dependabot PR and no Renovate PR
* ``--target`` repos that merged at least one Renovate PR and no Dependabot PR

The window is ``--since`` to ``--until`` (default 2024-01-01 to 2026-12-01). Only ``requests``
and the standard library are needed.

Usage
-----
    export GITHUB_TOKENS=ghp_aaa,ghp_bbb      # comma-separated; never put tokens in the code

    # 1. Sanity check: do the bot e-mail filters find commits in repos known to use each bot?
    python find_bot_repos.py --verify-emails --out out/ \\
        --known-dependabot owner/repo1,owner/repo2 --known-renovate owner/repo3,owner/repo4

    # 2. Main run (resumable: rerun the same command after a crash or Ctrl-C)
    python find_bot_repos.py --input seart_export.csv --out out/ --seed 42

Rate limits are per GitHub *user*, so extra tokens only help if each belongs to a different
person's account. Two tokens from one account share a single limit (the script warns about this).

Method
------
1. **Clean.** ``GET /repos/{owner}/{repo}`` for every row (redirects for renamed repos are
   followed). A repo is dropped if the call returns 404, or 403/451 (access blocked), or if it is
   private, a fork, or archived. Repos are then de-duplicated on the numeric repo id. Each removed
   repo is counted under the first rule it fails, in this order: invalid_name, not_found,
   unavailable, private, fork, archived, duplicate_id.
2. **Shuffle** the cleaned repos (sorted by repo id first, so the order depends only on the
   cleaned set and the seed) with ``random.Random(seed)``. The order is saved to
   ``shuffled_order.csv``.
3. **Commit screen** (core rate limit, 2 calls per repo). Count each bot's commits on the default
   branch in the window, filtering with the bot's noreply e-mail as ``author``. The count is read
   from the ``rel="last"`` page number of the ``Link`` header, with ``per_page=1``. 409 (empty
   repo) counts as 0. A repo is a *candidate* if either count is at least 1.
4. **Search confirm** (search rate limit, 30/min per user, 2 calls per repo). Search for merged
   PRs with ``author:app/dependabot`` / ``author:app/renovate`` and a ``merged:`` range covering
   the same window. ``total_count >= 1`` means the repo merged that bot's PRs.
   ``incomplete_results`` is recorded.
5. **Pilot.** The first ``--pilot-size`` repos in shuffled order are searched whether or not they
   are candidates. The miss rate per bot is (search yes, screen no) / (search yes). If either
   bot's miss rate exceeds ``--miss-threshold``, the run switches to *search-all* mode: every repo
   is searched, including a backfill of repos already processed. Otherwise it continues in
   *screen* mode, where only candidates are searched and non-candidates are assumed to have no
   merged bot PRs.
6. **Classify** each repo as dependabot, renovate, both, commit_only (bot commits but no merged
   bot PRs, e.g. Renovate branch automerge), or neither. ``both`` and ``commit_only`` don't count
   towards either target.
7. **Stop** once both the dependabot and renovate groups have reached ``--target``. The more
   common bot overshoots. ``results.csv`` marks the first ``--target`` repos of each group (by
   shuffled rank) as ``selected``; that is the random sample.

Outputs (in --out)
------------------
results.csv, flow_counts.json, pilot_report.json, validation_sample.csv, shuffled_order.csv,
api_log.jsonl (every API call: URL, status, time, rate-limit headers; never the token),
raw_responses.jsonl (raw response body of every call, by call_id), run.log, and state.sqlite
(resume state; delete --out to start from scratch).

Cost: one core call per input row to clean, plus 2 core calls per screened repo and 2 search
calls per searched repo. One account gives 5,000 core calls/h and 1,800 search calls/h.

Limitations
-----------
* Public repositories only. Metadata (stars, archived, ...) is as of the run, not the SEART
  snapshot.
* SEART-GHS only indexes repos with at least 10 stars and a fixed set of languages, so the
  population is "SEART-indexed repos", not all of GitHub.
* Self-hosted Renovate running under a custom account (not ``renovate[bot]`` / ``app/renovate``)
  and Dependabot-like tools under other accounts are not detected. Such repos land in
  ``neither``.
* The commit screen can miss merges where the bot is not the commit author: merge-commit
  history where only maintainers' commits fall in the window, squash merges re-authored by a
  maintainer, and merges into a non-default branch. The commits API filters on commit date,
  which can differ from the PR's merge date. The pilot measures this miss rate. In screen mode
  some misses remain, so a few ``both`` repos may be classified as single-bot.
* With a 200-repo pilot, Renovate may have only a handful of "search yes" repos, so its miss rate
  is imprecise; check the 95% interval in pilot_report.json and consider a larger --pilot-size.
* Search ``total_count`` can be an undercount when ``incomplete_results`` is true (flagged per
  repo in ``search_incomplete``).
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import math
import os
import random
import re
import sqlite3
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, quote, urlparse

import requests

API = "https://api.github.com"
BOTS = ("dependabot", "renovate")
BOT_EMAILS = {
    "dependabot": "49699333+dependabot[bot]@users.noreply.github.com",
    "renovate": "29139614+renovate[bot]@users.noreply.github.com",
}
GROUPS = ("dependabot", "renovate", "both", "commit_only", "neither")
NOT_DONE = ("error",)                     # groups retried on the next run
SKIP_GROUPS = ("error", "unavailable")    # groups left out of the pilot and backfill
REMOVAL_RULES = ("invalid_name", "not_found", "unavailable", "private", "fork", "archived", "duplicate_id")
SEARCH_INTERVAL = 60 / 30 + 0.1           # seconds between search calls on one token (<= 30/min)
MAX_5XX_RETRIES = 5
MAX_SECONDARY_RETRIES = 8
PROGRESS_EVERY = 50
VALIDATION_PER_GROUP = 50
NAME_RE = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9_.-]+$")

log = logging.getLogger("find_bot_repos")


class ApiError(RuntimeError):
    """A call failed for good (retries exhausted, or an unexpected status)."""


class RepoUnavailable(RuntimeError):
    """The repo disappeared or became blocked after cleaning."""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).astimezone(timezone.utc)


@dataclass(frozen=True)
class Window:
    """The study window [since, until), as the commits API and the search API each want it."""

    since: datetime
    until: datetime

    @property
    def since_param(self) -> str:
        return self.since.strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def until_param(self) -> str:
        return self.until.strftime("%Y-%m-%dT%H:%M:%SZ")

    @property
    def search_range(self) -> str:
        """Inclusive search range matching [since, until): 2024-01-01..2026-11-30 for the defaults."""
        if self.since.time() == dtime(0) and self.until.time() == dtime(0):
            return f"{self.since.date()}..{(self.until - timedelta(days=1)).date()}"
        fmt = "%Y-%m-%dT%H:%M:%S+00:00"
        return f"{self.since.strftime(fmt)}..{(self.until - timedelta(seconds=1)).strftime(fmt)}"


# --------------------------------------------------------------------------- GitHub client


@dataclass
class Token:
    index: int                      # 1-based position in GITHUB_TOKENS; the only thing ever logged
    value: str
    remaining: dict = field(default_factory=lambda: {"core": None, "search": None})
    reset: dict = field(default_factory=lambda: {"core": 0.0, "search": 0.0})
    next_search_at: float = 0.0
    last_used: float = 0.0


@dataclass
class ApiResponse:
    status: int
    body: Any
    headers: Mapping[str, str]
    url: str


def backoff(attempt: int, base: float, cap: float) -> float:
    """Exponential backoff with jitter."""
    return min(cap, base * 2 ** (attempt - 1)) * random.uniform(0.5, 1.5)


def is_rate_limited(r: requests.Response) -> bool:
    if r.status_code == 429:
        return True
    if r.status_code != 403:
        return False
    if r.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in r.headers:
        return True
    try:
        message = str(r.json().get("message", ""))
    except ValueError:
        message = r.text
    return "rate limit" in message.lower()


class GitHubClient:
    """GET requests with token rotation, per-resource rate-limit tracking, retries and logging."""

    def __init__(self, tokens: list[str], out_dir: Path) -> None:
        self.tokens = [Token(i + 1, t) for i, t in enumerate(tokens)]
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "find-bot-repos-script",
        })
        self.api_log = open(out_dir / "api_log.jsonl", "a", encoding="utf-8")
        self.raw_log = open(out_dir / "raw_responses.jsonl", "a", encoding="utf-8")
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        self.n_calls = 0

    # -- setup

    def init_tokens(self) -> None:
        """Read each token's current limits (free call) and warn if two tokens share an account."""
        logins = []
        for tok in self.tokens:
            r = self._send(tok, f"{API}/rate_limit", None, "core")
            if r is None or r.status_code == 401:
                raise SystemExit(f"GitHub token #{tok.index} in GITHUB_TOKENS was rejected or unreachable.")
            if r.ok:
                resources = r.json()["resources"]
                for res in ("core", "search"):
                    tok.remaining[res] = resources[res]["remaining"]
                    tok.reset[res] = float(resources[res]["reset"])
            if len(self.tokens) > 1:
                u = self._send(tok, f"{API}/user", None, "core", save_raw=False)
                logins.append(u.json().get("login") if u is not None and u.ok else None)
        seen: dict[str, int] = {}
        for tok, login in zip(self.tokens, logins):
            if login and login in seen:
                log.warning("Tokens #%d and #%d belong to the same account: rate limits are per account, "
                            "so the second one adds no capacity.", seen[login], tok.index)
            elif login:
                seen[login] = tok.index

    # -- requests

    def get(self, path: str, params: dict | None = None, resource: str = "core") -> ApiResponse:
        """GET with retries. Returns any final non-rate-limit, non-5xx response for the caller to judge."""
        url = path if path.startswith("http") else API + path
        n_5xx = n_secondary = 0
        while True:
            tok = self._pick_token(resource)
            tok.last_used = time.time()
            if resource == "search":
                tok.next_search_at = tok.last_used + SEARCH_INTERVAL
            r = self._send(tok, url, params, resource)

            if r is None or r.status_code >= 500:
                n_5xx += 1
                if n_5xx > MAX_5XX_RETRIES:
                    status = r.status_code if r is not None else "connection error"
                    raise ApiError(f"{url}: gave up after {MAX_5XX_RETRIES} retries (last: {status})")
                time.sleep(backoff(n_5xx, base=2, cap=120))
                continue

            if r.status_code in (403, 429) and is_rate_limited(r):
                retry_after = r.headers.get("Retry-After")
                if r.headers.get("X-RateLimit-Remaining") == "0" and retry_after is None:
                    continue    # primary limit: _pick_token switches token or waits for the reset
                n_secondary += 1
                if n_secondary > MAX_SECONDARY_RETRIES:
                    raise ApiError(f"{url}: still rate limited after {MAX_SECONDARY_RETRIES} retries")
                try:
                    wait = float(retry_after) + random.uniform(0, 2)
                except (TypeError, ValueError):
                    wait = backoff(n_secondary, base=60, cap=900)
                log.warning("Secondary rate limit (token #%d, %s): sleeping %.0fs", tok.index, resource, wait)
                time.sleep(wait)
                continue

            return ApiResponse(r.status_code, _json_or_text(r), r.headers, r.url)

    def _pick_token(self, resource: str) -> Token:
        """The usable token with the most headroom; sleep if none is usable yet."""
        while True:
            now = time.time()
            ready, wake = [], []
            for tok in self.tokens:
                if tok.remaining[resource] is not None and tok.remaining[resource] <= 0:
                    if now < tok.reset[resource] + 1:
                        wake.append(tok.reset[resource] + 1)
                        continue
                    tok.remaining[resource] = None      # the window has reset
                if resource == "search" and now < tok.next_search_at:
                    wake.append(tok.next_search_at)
                    continue
                ready.append(tok)
            if ready:
                return max(ready, key=lambda t: (t.remaining[resource] if t.remaining[resource] is not None
                                                 else 10 ** 9, -t.last_used))
            wait = max(0.05, min(wake) - now)
            if wait > 5:
                log.info("All tokens are out of %s quota: waiting %.0fs for the reset", resource, wait)
            time.sleep(wait)

    def _send(self, tok: Token, url: str, params: dict | None, resource: str,
              save_raw: bool = True) -> requests.Response | None:
        """One HTTP attempt. Logs it, saves the raw body, and updates the token's limits."""
        self.n_calls += 1
        call_id = f"{self.run_id}-{self.n_calls}"
        requested = requests.Request("GET", url, params=params).prepare().url
        entry: dict[str, Any] = {"call_id": call_id, "ts": utc_now(), "token": tok.index, "url": requested}
        t0 = time.time()
        try:
            r = self.session.get(url, params=params, timeout=60,
                                 headers={"Authorization": f"Bearer {tok.value}"})
        except requests.RequestException as exc:
            entry.update(status=None, error=f"{type(exc).__name__}: {exc}",
                         elapsed_ms=round((time.time() - t0) * 1000))
            self._write(self.api_log, entry)
            return None
        res = r.headers.get("X-RateLimit-Resource") or resource
        if res in tok.remaining and "X-RateLimit-Remaining" in r.headers:
            tok.remaining[res] = int(r.headers["X-RateLimit-Remaining"])
            tok.reset[res] = float(r.headers.get("X-RateLimit-Reset", 0))
        entry.update(
            status=r.status_code,
            final_url=r.url,
            redirects=len(r.history),
            elapsed_ms=round((time.time() - t0) * 1000),
            ratelimit={k: r.headers.get(f"X-RateLimit-{k.title()}")
                       for k in ("limit", "remaining", "used", "reset", "resource")},
            retry_after=r.headers.get("Retry-After"),
        )
        self._write(self.api_log, entry)
        if save_raw:
            self._write(self.raw_log, {"call_id": call_id, "url": requested, "status": r.status_code,
                                       "body": _json_or_text(r)})
        return r

    @staticmethod
    def _write(fh, entry: dict) -> None:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        fh.flush()

    def headroom(self, resource: str) -> str:
        known = [t.remaining[resource] for t in self.tokens if t.remaining[resource] is not None]
        return str(sum(known)) if known else "?"

    def close(self) -> None:
        self.api_log.close()
        self.raw_log.close()


def _json_or_text(r: requests.Response) -> Any:
    try:
        return r.json()
    except ValueError:
        return r.text


def read_tokens() -> list[str]:
    tokens = [t.strip() for t in os.environ.get("GITHUB_TOKENS", "").split(",") if t.strip()]
    if not tokens:
        raise SystemExit("Set GITHUB_TOKENS to one or more GitHub tokens, separated by commas.")
    return tokens


# --------------------------------------------------------------------------- GitHub queries


def count_from_link(resp: ApiResponse) -> int:
    """Item count of a per_page=1 listing: the rel="last" page number, else the items returned."""
    for part in resp.headers.get("Link", "").split(","):
        if 'rel="last"' in part:
            last_url = part.split(";")[0].strip().strip("<>")
            return int(parse_qs(urlparse(last_url).query)["page"][0])
    return len(resp.body) if isinstance(resp.body, list) else 0


def commit_count(client: GitHubClient, full_name: str, bot: str, window: Window) -> int:
    """Step 3: commits authored by the bot on the default branch within the window."""
    resp = client.get(f"/repos/{full_name}/commits", {
        "author": BOT_EMAILS[bot], "since": window.since_param, "until": window.until_param, "per_page": 1,
    })
    if resp.status == 409:          # empty repository
        return 0
    if resp.status in (403, 404, 451):
        raise RepoUnavailable(f"commits for {full_name}: HTTP {resp.status}")
    if resp.status != 200:
        raise ApiError(f"commits for {full_name}: HTTP {resp.status}")
    return count_from_link(resp)


def merged_pr_count(client: GitHubClient, full_name: str, bot: str, window: Window) -> tuple[int, bool]:
    """Step 4: (total_count, incomplete_results) of the bot's PRs merged within the window."""
    q = f"repo:{full_name} is:pr is:merged author:app/{bot} merged:{window.search_range}"
    resp = client.get("/search/issues", {"q": q, "per_page": 1}, resource="search")
    if resp.status != 200 or not isinstance(resp.body, dict):
        raise ApiError(f"search for {full_name} ({bot}): HTTP {resp.status}")
    return int(resp.body["total_count"]), bool(resp.body.get("incomplete_results"))


def search_both(client: GitHubClient, full_name: str, window: Window) -> tuple[dict, bool]:
    merged, incomplete = {}, False
    for bot in BOTS:
        merged[bot], inc = merged_pr_count(client, full_name, bot, window)
        incomplete = incomplete or inc
    return merged, incomplete


def classify(commits: Mapping[str, int | None], merged: Mapping[str, int | None]) -> str:
    """Step 6. Merged counts of None (not searched) are treated as 0."""
    dep = (merged.get("dependabot") or 0) >= 1
    ren = (merged.get("renovate") or 0) >= 1
    if dep and ren:
        return "both"
    if dep:
        return "dependabot"
    if ren:
        return "renovate"
    if any((c or 0) >= 1 for c in commits.values()):
        return "commit_only"
    return "neither"


# --------------------------------------------------------------------------- state (SQLite)

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS input_rows (
    row_idx INTEGER PRIMARY KEY,
    input_name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',          -- pending | kept | removed
    reason TEXT,                                     -- removal rule, if removed
    repo_id INTEGER, full_name TEXT, stars INTEGER, created_at TEXT, pushed_at TEXT
);
CREATE TABLE IF NOT EXISTS shuffled (
    rank INTEGER PRIMARY KEY, repo_id INTEGER NOT NULL UNIQUE, full_name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS results (
    repo_id INTEGER PRIMARY KEY, rank INTEGER NOT NULL, full_name TEXT NOT NULL,
    dependabot_commit_count INTEGER, renovate_commit_count INTEGER,
    dependabot_merged_prs INTEGER, renovate_merged_prs INTEGER,
    searched INTEGER NOT NULL DEFAULT 0, search_incomplete INTEGER NOT NULL DEFAULT 0,
    grp TEXT NOT NULL, error TEXT, processed_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)

    def meta(self, key: str, default: Any = None) -> Any:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_meta(self, key: str, value: Any) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))

    def count(self, sql: str, params: tuple = ()) -> int:
        return self.db.execute(sql, params).fetchone()[0]

    # input / cleaning
    def add_input(self, names: list[str]) -> None:
        with self.db:
            self.db.executemany("INSERT INTO input_rows (row_idx, input_name) VALUES (?, ?)", enumerate(names))

    def pending_rows(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT row_idx, input_name FROM input_rows WHERE status = 'pending' ORDER BY row_idx").fetchall()

    def mark_removed(self, row_idx: int, reason: str) -> None:
        with self.db:
            self.db.execute("UPDATE input_rows SET status = 'removed', reason = ? WHERE row_idx = ?",
                            (reason, row_idx))

    def save_lookup(self, row_idx: int, repo: dict) -> None:
        reason = next((rule for rule in ("private", "fork", "archived") if repo.get(rule)), None)
        with self.db:
            self.db.execute(
                "UPDATE input_rows SET status = ?, reason = ?, repo_id = ?, full_name = ?, stars = ?, "
                "created_at = ?, pushed_at = ? WHERE row_idx = ?",
                ("removed" if reason else "kept", reason, repo["id"], repo["full_name"],
                 repo.get("stargazers_count"), repo.get("created_at"), repo.get("pushed_at"), row_idx))

    def mark_duplicates(self) -> None:
        seen: set[int] = set()
        rows = self.db.execute(
            "SELECT row_idx, repo_id FROM input_rows WHERE status = 'kept' ORDER BY row_idx").fetchall()
        with self.db:
            for row in rows:
                if row["repo_id"] in seen:
                    self.db.execute("UPDATE input_rows SET status = 'removed', reason = 'duplicate_id' "
                                    "WHERE row_idx = ?", (row["row_idx"],))
                seen.add(row["repo_id"])

    # shuffled order
    def save_order(self, ordered: list[tuple[int, str]]) -> None:
        with self.db:
            self.db.executemany("INSERT INTO shuffled VALUES (?, ?, ?)",
                                [(rank, rid, name) for rank, (rid, name) in enumerate(ordered, 1)])

    def order(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT rank, repo_id, full_name FROM shuffled ORDER BY rank").fetchall()

    # results
    def done_ids(self) -> set[int]:
        q = f"SELECT repo_id FROM results WHERE grp NOT IN ({','.join('?' * len(NOT_DONE))})"
        return {row[0] for row in self.db.execute(q, NOT_DONE)}

    def save_result(self, rank: int, repo_id: int, full_name: str, commits: Mapping, merged: Mapping,
                    incomplete: bool, group: str, error: str | None = None) -> None:
        searched = any(merged.get(b) is not None for b in BOTS)
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO results VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (repo_id, rank, full_name, commits.get("dependabot"), commits.get("renovate"),
                 merged.get("dependabot"), merged.get("renovate"), int(searched), int(incomplete),
                 group, error, utc_now()))

    def group_counts(self) -> dict[str, int]:
        return {row[0]: row[1] for row in self.db.execute("SELECT grp, COUNT(*) FROM results GROUP BY grp")}

    def results(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT r.*, i.stars, i.created_at, i.pushed_at FROM results r "
            "LEFT JOIN input_rows i ON i.repo_id = r.repo_id AND i.status = 'kept' ORDER BY r.rank").fetchall()


# --------------------------------------------------------------------------- pipeline steps


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_config(store: Store, args: argparse.Namespace, input_hash: str) -> None:
    """Refuse to resume with settings that would change the sample."""
    config = {"input_sha256": input_hash, "name_column": args.name_column, "seed": args.seed,
              "since": args.since, "until": args.until, "pilot_size": args.pilot_size,
              "miss_threshold": args.miss_threshold}
    saved = store.meta("config")
    if saved is None:
        store.set_meta("config", config)
    elif saved != config:
        changed = sorted(k for k in config if saved.get(k) != config[k])
        raise SystemExit(f"{args.out} holds a run with different settings ({', '.join(changed)}). "
                         "Use the original settings to resume, or a new --out to start over.")


def load_input(store: Store, path: Path, name_column: str) -> None:
    if store.count("SELECT COUNT(*) FROM input_rows"):
        return
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        if name_column not in (reader.fieldnames or []):
            raise SystemExit(f"Column {name_column!r} not in {path}; columns: {reader.fieldnames}")
        names = [(row[name_column] or "").strip() for row in reader]
    store.add_input(names)
    log.info("Loaded %d rows from %s", len(names), path)


def clean_repos(client: GitHubClient, store: Store) -> bool:
    """Step 1. Returns True when every input row has been looked up."""
    pending = store.pending_rows()
    if pending:
        log.info("Cleaning: looking up %d repos (one core call each)", len(pending))
    failed = 0
    for i, row in enumerate(pending, 1):
        idx, name = row["row_idx"], row["input_name"]
        if not NAME_RE.match(name):
            store.mark_removed(idx, "invalid_name")
            continue
        try:
            resp = client.get(f"/repos/{name}")
        except ApiError as exc:
            log.warning("Lookup failed, will retry on the next run: %s", exc)
            failed += 1
            continue
        if resp.status == 404:
            store.mark_removed(idx, "not_found")
        elif resp.status in (403, 451):
            store.mark_removed(idx, "unavailable")
        elif resp.status == 200 and isinstance(resp.body, dict):
            store.save_lookup(idx, resp.body)
        else:
            log.warning("Lookup of %s returned HTTP %s, will retry on the next run", name, resp.status)
            failed += 1
        if i % 500 == 0:
            log.info("Cleaning: %d / %d looked up | core left %s", i, len(pending), client.headroom("core"))
    if failed:
        log.error("%d repos could not be looked up. Rerun the same command to retry them "
                  "(the shuffle waits until cleaning is complete).", failed)
        return False
    store.mark_duplicates()
    return True


def shuffle_repos(store: Store, seed: int) -> None:
    """Step 2."""
    if store.count("SELECT COUNT(*) FROM shuffled"):
        return
    kept = [(row["repo_id"], row["full_name"]) for row in store.db.execute(
        "SELECT repo_id, full_name FROM input_rows WHERE status = 'kept' ORDER BY repo_id")]
    random.Random(seed).shuffle(kept)
    store.save_order(kept)
    log.info("Shuffled %d cleaned repos with seed %d", len(kept), seed)


def process_repo(client: GitHubClient, store: Store, rank: int, repo_id: int, full_name: str,
                 search_all: bool, window: Window) -> str:
    """Steps 3, 4 and 6 for one repo. Returns its group."""
    commits: dict[str, int | None] = {b: None for b in BOTS}
    merged: dict[str, int | None] = {b: None for b in BOTS}
    try:
        for bot in BOTS:
            commits[bot] = commit_count(client, full_name, bot, window)
        incomplete = False
        if search_all or any(c >= 1 for c in commits.values()):
            merged, incomplete = search_both(client, full_name, window)
        group = classify(commits, merged)
        store.save_result(rank, repo_id, full_name, commits, merged, incomplete, group)
    except RepoUnavailable as exc:
        group = "unavailable"
        store.save_result(rank, repo_id, full_name, commits, merged, False, group, str(exc))
    except ApiError as exc:
        log.warning("Rank %d %s: %s (will retry on the next run)", rank, full_name, exc)
        group = "error"
        store.save_result(rank, repo_id, full_name, commits, {b: None for b in BOTS}, False, group, str(exc))
    return group


def backfill_searches(client: GitHubClient, store: Store, window: Window) -> None:
    """Search-all mode: search the processed repos that screen mode skipped."""
    rows = store.db.execute(
        f"SELECT * FROM results WHERE searched = 0 AND grp NOT IN ({','.join('?' * len(SKIP_GROUPS))}) "
        "ORDER BY rank", SKIP_GROUPS).fetchall()
    if not rows:
        return
    log.info("Search-all mode: backfilling searches for %d processed repos", len(rows))
    for row in rows:
        commits = {b: row[f"{b}_commit_count"] for b in BOTS}
        try:
            merged, incomplete = search_both(client, row["full_name"], window)
        except ApiError as exc:
            log.warning("Backfill search failed for %s, will retry on the next run: %s", row["full_name"], exc)
            continue
        store.save_result(row["rank"], row["repo_id"], row["full_name"], commits, merged, incomplete,
                          classify(commits, merged))


def wilson(k: int, n: int, z: float = 1.96) -> list[float] | None:
    if n == 0:
        return None
    p, d = k / n, 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return [round(max(0.0, mid - half), 4), round(min(1.0, mid + half), 4)]


def build_pilot_report(store: Store, pilot_n: int, threshold: float) -> dict:
    """Step 5: 2x2 table (commit screen x search) and miss rate per bot."""
    marks = ",".join("?" * len(SKIP_GROUPS))
    rows = store.db.execute(f"SELECT * FROM results WHERE rank <= ? AND searched = 1 AND grp NOT IN ({marks})",
                            (pilot_n, *SKIP_GROUPS)).fetchall()
    skipped = store.count(f"SELECT COUNT(*) FROM results WHERE rank <= ? AND grp IN ({marks})",
                          (pilot_n, *SKIP_GROUPS))
    bots = {}
    for bot in BOTS:
        t = Counter(((r[f"{bot}_commit_count"] or 0) >= 1, (r[f"{bot}_merged_prs"] or 0) >= 1) for r in rows)
        search_yes = t[(True, True)] + t[(False, True)]
        missed = t[(False, True)]
        bots[bot] = {
            "screen_yes_search_yes": t[(True, True)], "screen_yes_search_no": t[(True, False)],
            "screen_no_search_yes": missed, "screen_no_search_no": t[(False, False)],
            "search_yes": search_yes,
            "miss_rate": round(missed / search_yes, 4) if search_yes else None,
            "miss_rate_ci95": wilson(missed, search_yes),
        }
    exceeded = [b for b in BOTS if bots[b]["miss_rate"] is not None and bots[b]["miss_rate"] > threshold]
    return {
        "created_at": utc_now(), "pilot_size": pilot_n, "repos_in_table": len(rows),
        "repos_left_out": skipped, "miss_threshold": threshold, "bots": bots,
        "decision": "search_all" if exceeded else "screen", "exceeded_by": exceeded,
        "note": "miss_rate = screen_no_search_yes / search_yes; null when no pilot repo merged that bot's PRs",
    }


def print_pilot_report(report: dict) -> None:
    lines = [f"Pilot: {report['repos_in_table']} repos (rows = commit screen, columns = search)"]
    for bot, b in report["bots"].items():
        ci = b["miss_rate_ci95"]
        rate = (f"{b['screen_no_search_yes']}/{b['search_yes']} = {b['miss_rate']:.3f} "
                f"(95% CI {ci[0]:.3f}-{ci[1]:.3f})") if b["miss_rate"] is not None else "undefined (no search yes)"
        lines += [f"  {bot:<12} search yes  search no",
                  f"    screen yes {b['screen_yes_search_yes']:>9}  {b['screen_yes_search_no']:>9}",
                  f"    screen no  {b['screen_no_search_yes']:>9}  {b['screen_no_search_no']:>9}",
                  f"    miss rate {rate}"]
    lines.append(f"  decision: {report['decision']} (threshold {report['miss_threshold']})")
    log.info("\n".join(lines))
    for bot, b in report["bots"].items():
        if b["miss_rate"] is None:
            log.warning("No pilot repo merged %s PRs, so its miss rate is unknown. Consider a larger "
                        "--pilot-size (with a new --out).", bot)
        elif b["search_yes"] < 20:
            log.warning("The %s miss rate rests on only %d repos; see the 95%% interval.", bot, b["search_yes"])


def finish_pilot(client: GitHubClient, store: Store, args: argparse.Namespace, pilot_n: int,
                 window: Window) -> str:
    report = build_pilot_report(store, pilot_n, args.miss_threshold)
    (args.out / "pilot_report.json").write_text(json.dumps(report, indent=2))
    store.set_meta("pilot_report", report)
    print_pilot_report(report)
    mode = report["decision"]
    store.set_meta("mode", mode)
    if mode == "search_all":
        log.warning("Miss rate above %.3f for %s: SWITCHING TO SEARCH-ALL MODE (every repo is searched).",
                    args.miss_threshold, ", ".join(report["exceeded_by"]))
        store.set_meta("switched_to_search_all_at", utc_now())
        backfill_searches(client, store, window)
    else:
        log.info("Miss rates within threshold: continuing in screen mode (only candidates are searched).")
    return mode


def targets_met(store: Store, target: int) -> bool:
    counts = store.group_counts()
    return counts.get("dependabot", 0) >= target and counts.get("renovate", 0) >= target


def progress_line(store: Store, client: GitHubClient, mode: str) -> None:
    counts = store.group_counts()
    done = sum(n for g, n in counts.items() if g not in NOT_DONE)
    groups = " ".join(f"{g}={counts.get(g, 0)}" for g in GROUPS + ("unavailable", "error"))
    log.info("processed=%d %s | core left=%s search left=%s | mode=%s",
             done, groups, client.headroom("core"), client.headroom("search"), mode)


def main_loop(client: GitHubClient, store: Store, args: argparse.Namespace, window: Window) -> None:
    """Steps 3-7 over the shuffled order."""
    order = store.order()
    done = store.done_ids()
    pilot_n = min(args.pilot_size, len(order))
    mode = store.meta("mode", "pilot")
    if mode == "search_all":
        backfill_searches(client, store, window)
    log.info("Mode: %s | %d of %d repos already processed", mode, len(done), len(order))

    n_run = 0
    for row in order:
        rank, repo_id, full_name = row["rank"], row["repo_id"], row["full_name"]
        if mode == "pilot" and rank > pilot_n:
            mode = finish_pilot(client, store, args, pilot_n, window)
        if mode != "pilot" and targets_met(store, args.target):
            log.info("Both groups reached %d: stopping before rank %d.", args.target, rank)
            break
        if repo_id in done:
            continue
        process_repo(client, store, rank, repo_id, full_name, mode != "screen", window)
        n_run += 1
        if n_run % PROGRESS_EVERY == 0:
            progress_line(store, client, mode)
    else:
        if mode == "pilot":
            finish_pilot(client, store, args, pilot_n, window)
        if not targets_met(store, args.target):
            log.warning("Reached the end of the shuffled list before both groups reached %d.", args.target)
    progress_line(store, client, store.meta("mode", "pilot"))


# --------------------------------------------------------------------------- outputs


def pulls_link(full_name: str, bot: str, window: Window) -> str:
    q = f"is:pr is:merged author:app/{bot} merged:{window.search_range}"
    return f"https://github.com/{full_name}/pulls?q=" + quote(q, safe=":/.").replace("%20", "+")


def write_csv(path: Path, header: list[str], rows: list[list[Any]]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)


def write_outputs(store: Store, args: argparse.Namespace, window: Window, input_hash: str) -> None:
    results = store.results()

    # The random sample: the first --target repos of each single-bot group, in shuffled order
    selected: set[int] = set()
    for bot in BOTS:
        selected.update([r["repo_id"] for r in results if r["grp"] == bot][: args.target])

    def flag(v: Any) -> str:
        return "True" if v else "False"

    write_csv(args.out / "results.csv",
              ["shuffled_rank", "repo_id", "full_name", "stars", "created_at", "pushed_at",
               "dependabot_commit_count", "renovate_commit_count", "dependabot_merged_prs",
               "renovate_merged_prs", "searched", "search_incomplete", "group", "processed_at",
               "selected", "error"],
              [[r["rank"], r["repo_id"], r["full_name"], r["stars"], r["created_at"], r["pushed_at"],
                r["dependabot_commit_count"], r["renovate_commit_count"], r["dependabot_merged_prs"],
                r["renovate_merged_prs"], flag(r["searched"]), flag(r["search_incomplete"]), r["grp"],
                r["processed_at"], flag(r["repo_id"] in selected), r["error"] or ""] for r in results])

    write_csv(args.out / "shuffled_order.csv", ["shuffled_rank", "repo_id", "full_name"],
              [[r["rank"], r["repo_id"], r["full_name"]] for r in store.order()])

    rng = random.Random(args.seed)
    sample_rows = []
    for group in ("dependabot", "renovate", "both", "neither"):
        pool = [r for r in results if r["grp"] == group and (group not in BOTS or r["repo_id"] in selected)]
        for r in sorted(rng.sample(pool, min(VALIDATION_PER_GROUP, len(pool))), key=lambda r: r["rank"]):
            sample_rows.append([group, r["rank"], r["full_name"], r["dependabot_commit_count"],
                                r["renovate_commit_count"], r["dependabot_merged_prs"], r["renovate_merged_prs"],
                                pulls_link(r["full_name"], "dependabot", window),
                                pulls_link(r["full_name"], "renovate", window), ""])
    write_csv(args.out / "validation_sample.csv",
              ["group", "shuffled_rank", "full_name", "dependabot_commit_count", "renovate_commit_count",
               "dependabot_merged_prs", "renovate_merged_prs", "dependabot_prs_url", "renovate_prs_url",
               "manual_verdict"], sample_rows)

    removed = dict(store.db.execute(
        "SELECT reason, COUNT(*) FROM input_rows WHERE status = 'removed' GROUP BY reason").fetchall())
    counts = store.group_counts()
    pilot = store.meta("pilot_report")
    flow = {
        "generated_at": utc_now(),
        "input_file": str(args.input), "input_sha256": input_hash, "seed": args.seed,
        "since": args.since, "until": args.until, "search_merged_range": window.search_range,
        "target": args.target, "pilot_size": args.pilot_size, "miss_threshold": args.miss_threshold,
        "input_rows": store.count("SELECT COUNT(*) FROM input_rows"),
        "removed": {rule: removed.get(rule, 0) for rule in REMOVAL_RULES},
        "renamed_or_moved": store.count("SELECT COUNT(*) FROM input_rows WHERE status = 'kept' "
                                        "AND LOWER(full_name) != LOWER(input_name)"),
        "not_yet_looked_up": store.count("SELECT COUNT(*) FROM input_rows WHERE status = 'pending'"),
        "cleaned_total": store.count("SELECT COUNT(*) FROM input_rows WHERE status = 'kept'"),
        "processed": sum(n for g, n in counts.items() if g not in NOT_DONE),
        "errors_to_retry": counts.get("error", 0),
        "searched": store.count("SELECT COUNT(*) FROM results WHERE searched = 1"),
        "last_rank_processed": store.count("SELECT COALESCE(MAX(rank), 0) FROM results"),
        "groups": {g: counts.get(g, 0) for g in GROUPS + ("unavailable",)},
        "selected": {b: min(args.target, counts.get(b, 0)) for b in BOTS},
        "targets_reached": targets_met(store, args.target),
        "mode": store.meta("mode", "pilot"),
        "switched_to_search_all_at": store.meta("switched_to_search_all_at"),
        "pilot_miss_rates": ({b: {"miss_rate": v["miss_rate"], "ci95": v["miss_rate_ci95"],
                                  "search_yes": v["search_yes"]} for b, v in pilot["bots"].items()}
                             if pilot else None),
    }
    (args.out / "flow_counts.json").write_text(json.dumps(flow, indent=2))
    log.info("Wrote results.csv (%d repos), flow_counts.json, validation_sample.csv to %s", len(results), args.out)


# --------------------------------------------------------------------------- entry points


def verify_emails(client: GitHubClient, args: argparse.Namespace, window: Window) -> int:
    """Step 3 on repos known to use each bot; fails loudly if any shows 0 bot commits."""
    known = {"dependabot": [r.strip() for r in args.known_dependabot.split(",") if r.strip()],
             "renovate": [r.strip() for r in args.known_renovate.split(",") if r.strip()]}
    if not any(known.values()):
        raise SystemExit("--verify-emails needs --known-dependabot and/or --known-renovate (owner/repo,...)")
    failures = []
    for bot, repos in known.items():
        for repo in repos:
            try:
                n = commit_count(client, repo, bot, window)
            except (ApiError, RepoUnavailable) as exc:
                failures.append(f"{bot} {repo}: {exc}")
                continue
            log.info("%-10s %-45s %d commits by %s in the window", bot, repo, n, BOT_EMAILS[bot])
            if n == 0:
                failures.append(f"{bot} {repo}: 0 commits")
    if failures:
        log.error("EMAIL VERIFICATION FAILED. The commit screen would miss these repos:\n  %s\n"
                  "Check the repo really has %s commits in the window on its default branch, and the bot e-mails.",
                  "\n  ".join(failures), "/".join(BOTS))
        return 1
    log.info("Email verification passed.")
    return 0


def run(args: argparse.Namespace, window: Window) -> int:
    input_hash = file_sha256(args.input)
    store = Store(args.out / "state.sqlite")
    check_config(store, args, input_hash)
    client = GitHubClient(read_tokens(), args.out)
    client.init_tokens()
    try:
        load_input(store, args.input, args.name_column)
        if not clean_repos(client, store):
            return 1
        shuffle_repos(store, args.seed)
        main_loop(client, store, args, window)
        return 0
    except KeyboardInterrupt:
        log.warning("Interrupted. Progress is saved; rerun the same command to resume.")
        return 130
    finally:
        write_outputs(store, args, window, input_hash)
        client.close()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Find repos that merged Dependabot / Renovate PRs (see the "
                                            "docstring at the top of this file for the method).")
    p.add_argument("--input", type=Path, help="SEART-GHS CSV export")
    p.add_argument("--name-column", default="name", help='column holding "owner/repo" (default: name)')
    p.add_argument("--seed", type=int, default=42, help="shuffle seed (default: 42)")
    p.add_argument("--target", type=int, default=500, help="repos per bot group (default: 500)")
    p.add_argument("--pilot-size", type=int, default=200, help="repos searched unconditionally (default: 200)")
    p.add_argument("--miss-threshold", type=float, default=0.02,
                   help="pilot miss rate above which every repo is searched (default: 0.02)")
    p.add_argument("--since", default="2024-01-01T00:00:00Z", help="window start, inclusive")
    p.add_argument("--until", default="2026-12-01T00:00:00Z", help="window end, exclusive")
    p.add_argument("--out", type=Path, required=True, help="output directory (also holds the resume state)")
    p.add_argument("--verify-emails", action="store_true",
                   help="only run the commit screen on --known-* repos and exit (non-zero on failure)")
    p.add_argument("--known-dependabot", default="", help="owner/repo,... known to use Dependabot")
    p.add_argument("--known-renovate", default="", help="owner/repo,... known to use Renovate")
    args = p.parse_args(argv)
    if not args.verify_emails and args.input is None:
        p.error("--input is required (except with --verify-emails)")
    if args.input is not None and not args.input.is_file():
        p.error(f"--input {args.input} does not exist")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout),
                                  logging.FileHandler(args.out / "run.log", encoding="utf-8")])
    window = Window(parse_utc(args.since), parse_utc(args.until))
    if window.since >= window.until:
        raise SystemExit("--since must be before --until")
    if args.verify_emails:
        client = GitHubClient(read_tokens(), args.out)
        client.init_tokens()
        try:
            return verify_emails(client, args, window)
        finally:
            client.close()
    return run(args, window)


if __name__ == "__main__":
    sys.exit(main())
