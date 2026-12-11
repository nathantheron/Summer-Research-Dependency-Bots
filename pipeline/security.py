"""Security step: which bot PRs of the final repos fix a known vulnerability.

Reads the PRs Stage 4 saved (no new PR downloads), works out what each one updates
(parsing.py), and checks the old and new versions against the GitHub Advisory Database
(advisories.py, matching.py). A (PR, advisory) pair counts when:
  1. the old version is affected by a GitHub-reviewed advisory,
  2. the new version is not,
  3. the advisory was published before the PR was opened,
  4. the advisory is not withdrawn.
A security PR has at least one counted pair. The bots' own security markers are recorded
but not used for counting.

Results go to tables pr_security / security_pairs and to bot_prs.csv /
security_pairs.csv. Every run recomputes them; advisory answers are cached.
"""
import json

from . import config as C
from .advisories import AdvisoryLookup
from .db import set_meta, now
from .matching import MatchOptions, match_update
from .parsing import parse_pr
from .sampling import annotate, priority
from .stage4 import final_repos, export

PAIR_COLS = ["ecosystem", "package", "old_version", "new_version", "ecosystem_source",
             "ghsa_id", "cve_id", "severity", "advisory_summary", "advisory_published_at",
             "advisory_github_reviewed_at", "advisory_nvd_published_at",
             "advisory_withdrawn_at", "first_patched_versions", "published_before_pr",
             "counted"]


def analyse_pr(pr, lookup, options):
    """(pr_security row, [pair rows]) for one bot_prs row."""
    files = json.loads(pr["files"]) if pr["files"] else None
    parsed = parse_pr(pr["bot"], pr["title"], pr["body"], pr["head_ref"] or "", files or [])
    pairs = []
    for update in parsed.updates:
        for pair in match_update(update, pr["created_at"], lookup, options):
            pair["advisory_id_in_body"] = (pair["ghsa_id"] in parsed.ghsa_ids_in_body
                                           or (pair["cve_id"] or "") in parsed.cve_ids_in_body)
            pairs.append(pair)
    counted = sum(1 for p in pairs if p["counted"])
    info = {
        "n_updates": len(parsed.updates),
        "advisory_ecosystems": ";".join(sorted({e for u in parsed.updates for e in u.ecosystems})),
        "unmapped_ecosystem": parsed.unmapped_ecosystem or "",
        "bot_security_marker": parsed.bot_security_marker,
        "cve_ids_in_body": ";".join(parsed.cve_ids_in_body),
        "ghsa_ids_in_body": ";".join(parsed.ghsa_ids_in_body),
        "body_truncated": parsed.body_truncated,
        "n_pairs": len(pairs),
        "n_counted_pairs": counted,
        "is_security_pr": counted > 0,
    }
    return info, pairs


def run(db, gh, include_actions=False, require_cve=False):
    options = MatchOptions(include_actions=include_actions, require_cve=require_cve)
    lookup = AdvisoryLookup(gh, db)
    # In per-bot mode the sampled repos go first, alternating between the bots, so an
    # interrupted run covers the first repos of both groups.
    final = priority(annotate(db, list(final_repos(db))))
    if not final:
        raise SystemExit("No final repos: run stage4 (or quick) first.")
    n_prs = n_security = done = 0
    try:
        for k, repo in enumerate(final):
            rows = db.execute("SELECT * FROM bot_prs WHERE repo_id=? ORDER BY pr_number",
                              (repo["repo_id"],)).fetchall()
            results = [(pr, *analyse_pr(pr, lookup, options)) for pr in rows]
            with db:
                db.execute("DELETE FROM pr_security WHERE repo_id=?", (repo["repo_id"],))
                db.execute("DELETE FROM security_pairs WHERE repo_id=?", (repo["repo_id"],))
                for pr, info, pairs in results:
                    db.execute("INSERT INTO pr_security VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                               (pr["repo_id"], pr["pr_number"], info["n_updates"],
                                info["advisory_ecosystems"], info["unmapped_ecosystem"],
                                info["bot_security_marker"], info["cve_ids_in_body"],
                                info["ghsa_ids_in_body"], info["body_truncated"], info["n_pairs"],
                                info["n_counted_pairs"], info["is_security_pr"]))
                    for p in pairs:
                        db.execute("INSERT INTO security_pairs VALUES(%s)" % ",".join("?" * 19),
                                   [pr["repo_id"], pr["pr_number"]] +
                                   [p[c] for c in PAIR_COLS] + [p["advisory_id_in_body"]])
            n_prs += len(results)
            n_security += sum(1 for _, info, _ in results if info["is_security_pr"])
            print("  security: %d/%d %s: %d PRs, %d security" % (
                k + 1, len(final), repo["name"], len(results),
                sum(1 for _, info, _ in results if info["is_security_pr"])), flush=True)
            done = k + 1
    except KeyboardInterrupt:
        # Finished repos are already saved; write the CSVs from them before stopping.
        print("\nInterrupted after %d of %d repos; writing results so far. Run 'security' "
              "again to finish (finished lookups are cached)." % (done, len(final)))
    set_meta(db, "security:%s" % now(), json.dumps({
        "repos_done": done, "repos": len(final), "include_actions": include_actions, "require_cve": require_cve,
        "advisory_api_calls": lookup.api_calls, "advisory_cache_hits": lookup.cache_hits,
        "advisory_source": "GitHub Advisory Database via REST GET /advisories "
                           "(type=reviewed), state at fetch time"}))
    export(db)
    print("Security PRs: %d of %d bot PRs in %d of %d repos (advisory API calls: %d, cached: %d)"
          % (n_security, n_prs, done, len(final), lookup.api_calls, lookup.cache_hits))
    print("Wrote %s and %s" % (C.DATA / "bot_prs.csv", C.DATA / "security_pairs.csv"))
