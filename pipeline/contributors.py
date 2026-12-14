"""Human contributors (criterion: more than 2).

A human contributor is a distinct commit author on the default branch between START and
END_EXCLUSIVE (author date), from git log, with identities merged by email or name, that is
not a bot. Bots are identified by:
  1. GitHub account type Bot: GitHub Apps commit as <id>+<slug>[bot]@users.noreply.github.com
     (GraphQL's commit author `user` is a User only, so this address is how a Bot shows up);
  2. logins ending in [bot], -bot or _bot (logins from GitHub's link of each commit email to
     an account, and from noreply addresses);
  3. KNOWN_AUTOMATION accounts, matched on login or name;
  4. names matching "bot" or "auto" (case-insensitive): flagged, and each one is verified by
     hand (DECISIONS file: decision = bot or human). Until then it counts as unreviewed.

A repo passes with more than 2 human contributors, fails if it cannot reach 3 even if every
unreviewed identity is human, and otherwise waits for the review ('review').
"""
from __future__ import annotations

import csv
import json
import os
import re
import subprocess
import tempfile

from . import config as C
from .classify import utc

NOREPLY = re.compile(r"^(?:\d+\+)?([^@]+)@users\.noreply\.github\.com$", re.I)
NAME_PATTERN = re.compile(r"bot|auto", re.I)
BOT_SUFFIXES = ("[bot]", "-bot", "_bot")
# Automation accounts whose login or name does not give them away (compared lowercased,
# without a trailing [bot]).
KNOWN_AUTOMATION = {
    "github-actions", "actions-user", "dependabot", "dependabot-preview", "renovate",
    "mergify", "codecov-io", "codecov", "allcontributors", "all-contributors",
    "pre-commit-ci", "greenkeeper", "greenkeeperio", "snyk-bot", "pyup-bot", "pyup.io",
    "imgbot", "restyled-io", "deepsource-autofix", "deepsource-io", "sourcery-ai",
    "semantic-release-bot", "copilot", "copilot-swe-agent", "github-merge-queue",
    "weblate", "transifex", "crowdin", "lgtm-com", "whitesource-bolt-for-github",
    "mend-bolt-for-github", "stale", "release-drafter", "readthedocs",
}
DECISIONS = "contributor_decisions.csv"     # in the data folder; columns: name, decision
LOGIN_BATCH = 50                            # commits per GraphQL login lookup


def norm_name(name):
    return " ".join((name or "").split()).casefold()


def norm_email(email):
    return (email or "").strip().lower()


# --- network -----------------------------------------------------------------------------

def git_log(repo_name, timeout=None):
    """Network: ('ok', [(sha, name, email, author date UTC)]) for commits on the default
    branch authored in the window | ('gone', None) | ('pending', None).

    A bare, single-branch clone with commits only (no trees or files), cut at START by
    commit date: about a second and a few hundred KB for most repos. Anonymous, no prompts."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1")
    with tempfile.TemporaryDirectory(prefix="contributors-") as tmp:
        clone = ["git", "-c", "credential.helper=", "clone", "--quiet", "--bare",
                 "--single-branch", "--no-tags", "--filter=tree:0",
                 "--shallow-since=" + C.START[:10],
                 "https://github.com/%s.git" % repo_name, tmp]
        try:
            p = subprocess.run(clone, env=env, capture_output=True, text=True,
                               timeout=timeout or C.GIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            return "pending", None
        if p.returncode:
            err = p.stderr.lower()
            if "no commits selected" in err:           # nothing committed since START
                return "ok", []
            if "not found" in err or "could not read username" in err:
                return "gone", None                    # deleted, private or blocked
            return "pending", None
        try:
            log = subprocess.run(
                ["git", "-C", tmp, "-c", "log.mailmap=false", "log",
                 "--format=%H%x00%an%x00%ae%x00%aI", "HEAD"],
                env=env, capture_output=True, text=True, timeout=timeout or C.GIT_TIMEOUT)
        except subprocess.TimeoutExpired:
            return "pending", None
        if log.returncode:
            return "pending", None
    return "ok", parse_log(log.stdout)


def parse_log(text):
    """git log lines (sha NUL name NUL email NUL ISO author date) -> commits authored in
    [START, END_EXCLUSIVE)."""
    out = []
    for line in text.splitlines():
        parts = line.split("\x00")
        if len(parts) != 4:
            continue
        sha, name, email, date = parts
        date = utc(date)
        if C.START <= date < C.END_EXCLUSIVE:
            out.append((sha, name, email, date))
    return out


def logins_query(shas):
    fields = "\n".join('c%d: object(oid: "%s") { ... on Commit { author { user { login } } } }'
                       % (i, s) for i, s in enumerate(shas))
    return "query($id: ID!) { node(id: $id) { ... on Repository {\n%s\n} } }" % fields


def fetch_logins(gh, node_id, commits):
    """Network: {email: GitHub login} for each author email, from one commit per email
    (GitHub links a commit to an account by its email). None if a query failed."""
    first = {}
    for sha, _, email, _ in commits:
        first.setdefault(norm_email(email), sha)
    items = list(first.items())
    out = {}
    for i in range(0, len(items), LOGIN_BATCH):
        part = items[i:i + LOGIN_BATCH]
        try:
            data, _ = gh.graphql(logins_query([s for _, s in part]), {"id": node_id})
        except Exception:
            return None
        node = (data or {}).get("node")
        if node is None:
            return None
        for k, (email, _) in enumerate(part):
            user = ((node.get("c%d" % k) or {}).get("author") or {}).get("user")
            if user and user.get("login"):
                out[email] = user["login"]
    return out


# --- identities and bots (no I/O) ------------------------------------------------------

def merge_identities(commits, logins=None):
    """Union-find over (name, email): two identities are one person if they share an email
    (case-insensitive) or a name (case- and whitespace-insensitive).
    Returns [{'names', 'emails', 'logins', 'n_commits'}], biggest first."""
    logins = logins or {}
    parent = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    pairs = {}
    for _, name, email, _ in commits:
        key = (name.strip(), norm_email(email))
        pairs[key] = pairs.get(key, 0) + 1
        nodes = [("e", key[1])] * bool(key[1]) + [("n", norm_name(name))] * bool(norm_name(name))
        for n in nodes[1:]:
            parent[find(n)] = find(nodes[0])
        if nodes:
            find(nodes[0])
    groups = {}
    for (name, email), n in pairs.items():
        root = find(("e", email) if email else ("n", norm_name(name)))
        g = groups.setdefault(root, {"names": set(), "emails": set(), "logins": set(),
                                     "n_commits": 0})
        if name:
            g["names"].add(name)
        if email:
            g["emails"].add(email)
            m = NOREPLY.match(email)
            if m:
                g["logins"].add(m.group(1))
            if logins.get(email):
                g["logins"].add(logins[email])
        g["n_commits"] += n
    out = [{k: sorted(v) if isinstance(v, set) else v for k, v in g.items()}
           for g in groups.values()]
    return sorted(out, key=lambda g: (-g["n_commits"], g["names"]))


def strip_bot(s):
    s = s.strip().lower()
    return s[:-5] if s.endswith("[bot]") else s


def bot_rule(identity):
    """The first bot rule an identity meets: 'bot_account', 'login_suffix', 'known_account',
    'name_pattern' (needs a manual check), or None (human)."""
    for e in identity["emails"]:
        m = NOREPLY.match(e)
        if m and m.group(1).lower().endswith("[bot]"):
            return "bot_account"
    if any(l.lower().endswith(BOT_SUFFIXES) for l in identity["logins"]):
        return "login_suffix"
    if any(strip_bot(x) in KNOWN_AUTOMATION for x in identity["logins"] + identity["names"]):
        return "known_account"
    if any(NAME_PATTERN.search(n) for n in identity["names"]):
        return "name_pattern"
    return None


def flagged_names(identity):
    return [n for n in identity["names"] if NAME_PATTERN.search(n)]


def is_human(identity, decisions):
    """True / False, or None while a flagged name has no decision yet. decisions:
    {normalised name: 'bot' | 'human'}. An identity with any name verified as a bot is a bot."""
    rule = identity["rule"] if "rule" in identity else bot_rule(identity)
    if rule is None:
        return True
    if rule != "name_pattern":
        return False
    found = [decisions.get(norm_name(n)) for n in flagged_names(identity)]
    if "bot" in found:
        return False
    return True if all(d == "human" for d in found) else None


def verdict(identities, decisions):
    """('pass' | 'fail' | 'review', humans, unreviewed)."""
    states = [is_human(i, decisions) for i in identities]
    humans, open_ = states.count(True), states.count(None)
    if humans >= C.MIN_HUMAN_CONTRIBUTORS:
        return "pass", humans, open_
    if humans + open_ < C.MIN_HUMAN_CONTRIBUTORS:
        return "fail", humans, open_
    return "review", humans, open_


def load_decisions(path=None):
    """{normalised name: 'bot' | 'human'} from DATA/contributor_decisions.csv (rows with an
    empty decision are ignored). Missing file = no decisions yet."""
    path = path or C.DATA / DECISIONS
    if not os.path.exists(path):
        return {}
    out = {}
    with open(path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            d = (row.get("decision") or "").strip().lower()
            if d in ("bot", "human"):
                out[norm_name(row.get("name"))] = d
            elif d:
                raise SystemExit("%s: decision for %r must be 'bot' or 'human', not %r"
                                 % (path, row.get("name"), d))
    return out


def identities_of(db, repo_id):
    return [dict(names=json.loads(r["names"]), emails=json.loads(r["emails"]),
                 logins=json.loads(r["logins"]), n_commits=r["n_commits"], rule=r["rule"])
            for r in db.execute("SELECT * FROM contributors WHERE repo_id=? ORDER BY idx",
                                (repo_id,))]
