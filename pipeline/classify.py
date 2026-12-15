"""Pure functions implementing the criteria (no I/O)."""
from __future__ import annotations

import re
import statistics
from datetime import datetime, timedelta, timezone
from fnmatch import fnmatchcase

from . import config as C


def file_ecosystem(path):
    base = path.rsplit("/", 1)[-1]
    if base in C.JS_FILES:
        return "js"
    if base in C.PY_FILES or any(fnmatchcase(base, g) for g in C.PY_GLOBS):
        return "python"
    return None


def classify_pr(paths):
    """js / python / mixed (dependency files of both) / other."""
    found = {file_ecosystem(p) for p in paths} - {None}
    if len(found) == 2:
        return "mixed"
    return found.pop() if found else "other"


def bot_of(author):
    """GraphQL gives apps __typename=Bot and a login without the [bot] suffix.
    Requiring Bot keeps out human accounts that share the name."""
    if not author or author.get("__typename") != "Bot":
        return None
    login = author["login"]
    login = login[:-5] if login.endswith("[bot]") else login
    return login if login in C.BOTS else None


def in_window(ts):
    return bool(ts) and C.START <= ts < C.END_EXCLUSIVE


def dependabot_segment(head_ref):
    if head_ref.startswith("dependabot/"):
        parts = head_ref.split("/")
        return parts[1] if len(parts) > 2 else "(unparsed)"
    if re.match(r"dependabot[-_]", head_ref):
        return "(custom-separator)"   # pull-request-branch-name.separator
    return "(unparsed)"


def language_share(primary, sizes, total):
    """(ecosystem, share of codebase bytes). sizes: {language: bytes}."""
    eco = C.PRIMARY_LANGUAGES.get(primary)
    if eco is None or not total:
        return None, 0.0
    num = sum(b for lang, b in sizes.items() if C.PRIMARY_LANGUAGES.get(lang) == eco)
    return eco, num / total


def utc(ts):
    """GitHub timestamp -> 'YYYY-MM-DDTHH:MM:SSZ' in UTC (commit dates keep the author's
    offset), so the strings compare correctly. None stays None."""
    if not ts:
        return ts
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_repo(is_fork, is_archived, stars, eco, created_at=None, last_commit_at=None):
    """First failed Stage 2 criterion, or 'pass'. eco: 'python' if GitHub's primary language
    is Python, else None (language_share is stored for reference, not checked).
    created_at / last_commit_at: UTC strings; None = not looked up yet (not checked;
    stage2.recheck looks such repos up again); '' = GitHub has none (empty repo), which fails."""
    if is_fork:
        return "fork"
    if is_archived:
        return "archived"
    if stars < C.MIN_STARS:
        return "stars"
    if created_at is not None and not created_at < C.CREATED_BEFORE:
        return "created"
    if last_commit_at is not None and not last_commit_at >= C.LAST_COMMIT_AFTER:
        return "last_commit"
    if eco is None:
        return "primary_language"
    return "pass"


def median_commits(weeks):
    return statistics.median(weeks)


def activity_weeks(start=None, end_exclusive=None):
    """(since, until) of each full 7-day week from START that ends before END_EXCLUSIVE,
    as UTC strings; until is the week's last second (GitHub's history filter includes it).
    2024-01-01 .. 2026-12-01 gives 152 weeks, the last ending 2026-11-29T23:59:59Z."""
    fmt = "%Y-%m-%dT%H:%M:%SZ"
    t = datetime.strptime(start or C.START, fmt)
    end = datetime.strptime(end_exclusive or C.END_EXCLUSIVE, fmt)
    weeks = []
    while t + timedelta(days=7) <= end:
        weeks.append((t.strftime(fmt), (t + timedelta(days=7, seconds=-1)).strftime(fmt)))
        t += timedelta(days=7)
    return weeks


def criterion5(prs):
    """prs: iterable of (bot, ecosystem, state). A bot needs at least MIN_BOT_PRS merged PRs
    that touch Python dependency files (ecosystem 'python' or 'mixed'); open, closed-unmerged
    and non-Python PRs do not count. Returns the label and, per bot,
    {'merged': all merged PRs, 'merged_python': those touching Python dependency files}."""
    counts = {b: {"merged": 0, "merged_python": 0} for b in C.BOTS}
    for bot, eco, state in prs:
        if state == "MERGED":
            counts[bot]["merged"] += 1
            counts[bot]["merged_python"] += eco in ("python", "mixed")
    ok = [b for b in C.BOTS if counts[b]["merged_python"] >= C.MIN_BOT_PRS]
    label = None if not ok else "both" if len(ok) == 2 else ok[0] + "_only"
    return label, counts


def wilson(k, n, z=1.96):
    if not n:
        return None, None
    p, d = k / n, 1 + z * z / n
    mid = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return max(0.0, mid - half), min(1.0, mid + half)
