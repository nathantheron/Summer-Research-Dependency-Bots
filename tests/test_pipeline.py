import sqlite3
import csv, json, types
import pytest
from pipeline import config as C, classify as K, db as D, contributors as KC
import time
from pipeline import quick, stage1, stage2, stage3, stage4, stage5, stage6
from pipeline.github import Deadline, GitHub, GraphQLError, pmap


class R:
    def __init__(s, code=200, body=None, headers=None):
        s.status_code, s._b, s.headers = code, body, headers or {}
        s.text = json.dumps(body)
    def json(s): return s._b


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DATA", tmp_path)
    monkeypatch.setattr(C, "MIN_BOT_PRS", 10)     # the fixtures below have about 10 bot PRs
    # Never clone in tests: every repo has three human commit authors in the window.
    monkeypatch.setattr(KC, "git_log", lambda name, timeout=None: ("ok", AUTHORS))
    monkeypatch.setattr(KC, "fetch_logins", lambda gh, node_id, commits: {})
    return D.connect(":memory:")


AUTHORS = [("s%d" % i, "Person %d" % i, "p%d@x.org" % i, "2025-01-01T00:00:00Z") for i in range(3)]


def humans(db, repo_id, n=3, extra=()):
    """Store n human identities (plus `extra` identity dicts) for a repo."""
    ids = [dict(names=["Person %d" % i], emails=["p%d@x.org" % i], logins=[], n_commits=1, rule=None)
           for i in range(n)] + list(extra)
    with db:
        for k, i in enumerate(ids):
            db.execute("insert into contributors values(?,?,?,?,?,?,?)",
                       (repo_id, k, json.dumps(i["names"]), json.dumps(i["emails"]),
                        json.dumps(i["logins"]), i["n_commits"], i["rule"]))


@pytest.mark.parametrize("p,e", [
    ("package.json", "js"), ("a/b/pnpm-lock.yaml", "js"), ("x/requirements-dev.txt", "python"),
    ("requirements.txt", "python"), ("requirements/base.txt", None), ("uv.lock", "python"),
    (".github/workflows/ci.yml", None), ("my-package.json", None), ("pipfile", None)])
def test_file(p, e): assert K.file_ecosystem(p) == e


def test_classify():
    assert K.classify_pr(["package.json", "README.md"]) == "js"
    assert K.classify_pr(["package.json", "a/setup.py"]) == "mixed"
    assert K.classify_pr(["Dockerfile"]) == K.classify_pr([]) == "other"


def test_bots():
    assert K.bot_of({"__typename": "Bot", "login": "renovate"}) == "renovate"
    assert K.bot_of({"__typename": "User", "login": "renovate"}) is None
    assert K.bot_of({"__typename": "Bot", "login": "dependabot[bot]"}) == "dependabot"
    assert K.bot_of(None) is None


def test_window_edges():
    assert K.in_window("2024-01-01T00:00:00Z") and K.in_window("2026-11-30T23:59:59Z")
    assert not K.in_window("2023-12-31T23:59:59Z") and not K.in_window("2026-12-01T00:00:00Z")


def test_activity_weeks_are_152_full_weeks():
    w = K.activity_weeks()
    assert len(w) == 152
    assert w[0] == ("2024-01-01T00:00:00Z", "2024-01-07T23:59:59Z")
    assert w[-1] == ("2026-11-23T00:00:00Z", "2026-11-29T23:59:59Z")     # 2026-11-30 left out
    assert all(a[1] < b[0] for a, b in zip(w, w[1:]))                      # no overlap, no gap


def test_primary_language_python_only():
    assert K.language_share("Python", {"Python": 60, "C": 40}, 100) == ("python", .6)
    assert K.check_repo(0, 0, 10, "python") == "pass"             # no minimum share
    assert K.language_share("TypeScript", {"TypeScript": 100}, 100)[0] is None
    assert K.language_share("JavaScript", {"Python": 90, "JavaScript": 10}, 100)[0] is None
    assert K.check_repo(0, 0, 10, None) == "primary_language"
    assert K.check_repo(0, 0, 9, "python") == "stars"
    assert K.language_share("Go", {"Go": 1}, 1)[0] is None


def test_criterion5_is_per_bot():
    n, M = C.MIN_BOT_PRS, "MERGED"
    assert n == 50
    assert K.criterion5([("dependabot", "python", M)] * (n - 1) + [("renovate", "python", M)] * (n - 1))[0] is None
    assert K.criterion5([("dependabot", "python", M)] * n + [("renovate", "python", M)] * (n - 1))[0] == "dependabot_only"
    assert K.criterion5([("dependabot", "python", M)] * n + [("renovate", "mixed", M)] * n)[0] == "both"


def test_criterion5_counts_only_python_prs():
    """Only PRs touching Python dependency files ('python' or 'mixed') count toward the
    threshold; JS, GitHub Actions, Docker and not-downloaded PRs do not."""
    n, M = C.MIN_BOT_PRS, "MERGED"
    label, counts = K.criterion5([("renovate", "js", M)] * n + [("renovate", "other", M)] * n
                                 + [("renovate", None, M)] * n)
    assert label is None and counts["renovate"] == {"merged": 3 * n, "merged_python": 0}
    mix = [("dependabot", "python", M)] * (n - 1) + [("dependabot", "js", M)] * n
    assert K.criterion5(mix)[0] is None
    label, counts = K.criterion5(mix + [("dependabot", "mixed", M)])
    assert label == "dependabot_only" and counts["dependabot"] == {"merged": 2 * n, "merged_python": n}


def test_criterion5_counts_only_merged_prs():
    n = C.MIN_BOT_PRS
    unmerged = [("dependabot", "python", "OPEN")] * n + [("dependabot", "python", "CLOSED")] * n
    assert K.criterion5(unmerged + [("dependabot", "python", "MERGED")] * (n - 1))[0] is None
    label, counts = K.criterion5(unmerged + [("dependabot", "python", "MERGED")] * n)
    assert label == "dependabot_only" and counts["dependabot"] == {"merged": n, "merged_python": n}


def test_segments():
    assert K.dependabot_segment("dependabot/npm_and_yarn/a/b-1") == "npm_and_yarn"
    assert K.dependabot_segment("dependabot-pip-x-1") == "(custom-separator)"


def test_months():
    m = stage1.expected_months()
    assert len(m) == 35 and m[0] == "202401" and m[-1] == "202611"


class BQ:
    def __init__(s, months): s.months, s.calls = months, []
    def list_tables(s, _): return [types.SimpleNamespace(table_id=m) for m in s.months]
    def get_table(s, _): return types.SimpleNamespace(num_rows=1)
    def query(s, sql, job_config):
        s.calls.append(job_config)
        return types.SimpleNamespace(total_bytes_processed=1000, job_id="j", result=lambda page_size: [
            {"repo_id": 1, "repo_name": "a/b", "actor": "renovate[bot]", "n_events": 3}])


def test_stage1_gates(db):
    assert "payload" not in stage1.SQL
    with pytest.raises(SystemExit, match="202611"):
        stage1.run(db, BQ(stage1.expected_months()[:-1]))
    for kw in ({"tty": False}, {"tty": True, "ask": lambda _: "no"}):
        bq = BQ(stage1.expected_months())
        with pytest.raises(SystemExit): stage1.run(db, bq, **kw)
        assert len(bq.calls) == 1 and bq.calls[0].dry_run
    bq = BQ(stage1.expected_months())
    stage1.run(db, bq, ask=lambda _: "yes", tty=True)
    assert bq.calls[1].maximum_bytes_billed == 1051 and not bq.calls[1].dry_run
    assert db.execute("select count(*) from candidates").fetchone()[0] == 1


def meta(i, name, **kw):
    return dict(dict(id="N%d" % i, databaseId=i, nameWithOwner=name, isFork=False, isArchived=False,
                     stargazerCount=50, description="d", primaryLanguage={"name": "Python"},
                     createdAt="2020-01-01T00:00:00Z",
                     defaultBranchRef={"target": {"committedDate": "2026-11-01T12:00:00+02:00"}},
                     languages={"totalSize": 100, "edges": [{"size": 95, "node": {"name": "Python"}}]}), **kw)


def test_stage2_rename_and_reused_name(db):
    with db:
        db.executemany("insert into candidates values(?,?,?,?)", [
            (1, "a/ok", "x", 1), (2, "a/reused", "x", 1), (3, "a/gone", "x", 1)])
    live = {"a/ok": meta(1, "a/ok"), "a/reused": meta(99, "a/reused"), "z/new": meta(2, "z/new")}
    class GH:
        def graphql(s, q, v):
            n = len(v) // 2
            names = ["%s/%s" % (v["o%d" % i], v["n%d" % i]) for i in range(n)]
            if n > 1: raise GraphQLError("timeout")      # exercises splitting
            return {"r0": live.get(names[0])}, {} if names[0] in live else {"r0": "NOT_FOUND"}
        def rest(s, path, **k):
            return R(200, {"id": 2, "full_name": "z/new"}) if path.endswith("/2") else R(404, {})
    stage2.run(db, GH())
    got = {r["repo_id"]: (r["status"], r["name"]) for r in db.execute("select * from repos")}
    assert got == {1: ("done", "a/ok"), 2: ("done", "z/new"), 3: ("gone", None)}


def weekly_graphql(counts, fail_over=None, missing=False, empty=False, bots=None):
    """Fake GitHub GraphQL for Stage 3: counts[i] commits in week i of the window, bots[i]
    of them by bots (default 0). Queries asking for more than fail_over weeks fail as a
    whole (as a timeout would)."""
    bots = bots or [0] * len(counts)
    starts = {s: i for i, (s, _) in enumerate(K.activity_weeks())}
    asked = []
    def graphql(q, v):
        import re
        fields = re.findall(r'(w\d+): history\(since: "([^"]+)"', q)
        asked.append(len(fields))
        if fail_over and len(fields) > fail_over:
            raise GraphQLError("timeout")
        if missing:
            return {"node": None}, {"node": "NOT_FOUND"}
        if empty:
            return {"node": {"defaultBranchRef": None}}, {}
        assert q.count("author: {emails: [") == len(fields)
        assert all(e in q for e in C.BOT_COMMIT_EMAILS)
        out = {}
        for a, since in fields:
            out[a] = {"totalCount": counts[starts[since]]}
            out["b" + a[1:]] = {"totalCount": bots[starts[since]]}
        return {"node": {"defaultBranchRef": {"target": out}}}, {}
    return graphql, asked


def test_stage3_weekly_commits_over_window(db):
    with db:
        db.execute("insert into repos(repo_id,name,node_id,verdict) values(1,'a/b','N1','pass')")
    rs = [R(202, {}), R(200, [{"total": 0}] * 52)]                       # last 52 weeks: quiet
    link = {"Link": '<https://api.github.com/x?per_page=1&page=2>; rel="next", '
                    '<https://api.github.com/x?per_page=1&page=345>; rel="last"'}
    rest = lambda p, **k: R(200, [{}], link) if p.endswith("/commits") else rs.pop(0)
    # 3 commits a week; bots made 2 of them in the first 76 weeks and all 3 after that, so
    # the median of all commits is 3 but the median of normal commits is 0.5.
    graphql, asked = weekly_graphql([3] * 152, bots=[2] * 76 + [3] * 76)
    stage3.run(db, types.SimpleNamespace(rest=rest, graphql=graphql, pause=lambda s: None))
    row = db.execute("select * from commits").fetchone()
    assert (row["window_status"], row["window_median"], row["window_human_median"],
            row["total_commits"]) == ("ok", 3, 0.5, 345)
    assert json.loads(row["window_bot_weeks"]) == [2] * 76 + [3] * 76
    assert len(json.loads(row["window_weeks"])) == 152 and asked == [26] * 5 + [22]
    # the normal-commit median fails, so no git log is read
    assert row["contributors_status"] is None
    assert (row["status"], row["median"]) == ("ok", 0)                  # kept, not a criterion
    stage3.run(db, types.SimpleNamespace(rest=rest, graphql=graphql, pause=lambda s: None))
    assert asked == [26] * 5 + [22]                                      # not asked again


def test_stage3_recollects_weeks_counted_without_bots(db):
    """Weekly counts collected before bot commits were counted are collected again."""
    with db:
        db.execute("insert into repos(repo_id,name,node_id,verdict) values(1,'a/b','N1','pass')")
        db.execute("insert into commits(repo_id,status,window_status,window_median,window_weeks,"
                   "total_commits,contributors_status,human_contributors) "
                   "values(1,'ok','ok',2,'[2]',500,'ok',3)")
    graphql, asked = weekly_graphql([2] * 152, bots=[1] * 152)
    stage3.run(db, types.SimpleNamespace(rest=None, graphql=graphql, pause=lambda s: None))
    row = db.execute("select * from commits").fetchone()
    assert (row["window_median"], row["window_human_median"]) == (2, 1) and asked


def test_stage3_weekly_query_split_on_failure():
    graphql, asked = weekly_graphql(list(range(152)), fail_over=13)
    status, counts = stage3.fetch_weeks(types.SimpleNamespace(graphql=graphql), "N", K.activity_weeks())
    assert status == "ok" and counts == [(n, 0) for n in range(152)]
    graphql, _ = weekly_graphql([0] * 152, fail_over=1)                  # fails at every size
    assert stage3.fetch_weeks(types.SimpleNamespace(graphql=graphql), "N", K.activity_weeks()) == ("pending", None)
    graphql, _ = weekly_graphql([], missing=True)
    assert stage3.fetch_weeks(types.SimpleNamespace(graphql=graphql), "N", K.activity_weeks()) == ("gone", None)
    graphql, _ = weekly_graphql([], empty=True)
    assert stage3.fetch_weeks(types.SimpleNamespace(graphql=graphql), "N", K.activity_weeks()) == ("no_data", None)


def test_final_repos_use_normal_commit_median(db):
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','python',.97,'{}')")
        db.execute("insert into commits(repo_id,status,median,window_status,window_median,"
                   "window_human_median,total_commits,human_contributors,contributors_status) "
                   "values(1,'ok',3,'ok',3,0.5,500,3,'ok')")
        humans(db, 1)
        db.execute("insert into scans values(1,'ok','')")
        for n in range(1, 11):
            db.execute("insert into bot_prs(repo_id,pr_number,bot,ecosystem,state) "
                       "values(1,?,'dependabot','python','MERGED')", (n,))
    assert list(stage4.final_repos(db)) == []          # 3 commits a week, but 0.5 normal ones
    with db:
        db.execute("update commits set window_human_median=1, median=0")
    [f] = stage4.final_repos(db)
    assert (f["median_weekly_normal_commits"], f["median_weekly_commits"],
            f["median_weekly_commits_last_52w"]) == (1, 3, 0)


def test_state_db_keeps_one_window(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DATA", tmp_path)
    db = D.connect()
    D.check_window(db)                                                   # new: records it
    assert D.get_meta(db, "window") == "2024-01-01T00:00:00Z..2026-12-01T00:00:00Z"
    monkeypatch.setattr(C, "START", "2025-01-01T00:00:00Z")
    with pytest.raises(SystemExit, match="collected for PRs opened 2024-01-01"):
        D.check_window(db)


def test_window_of_older_state_db_comes_from_run_records(db, monkeypatch):
    """Databases from before meta 'window' existed: the latest run's recorded config."""
    D.set_meta(db, "run:quick:2026-12-01T00:00:00Z", json.dumps(
        {"config": {"START": "'2023-01-01T00:00:00Z'", "END_EXCLUSIVE": "'2026-12-01T00:00:00Z'"}}))
    D.set_meta(db, "run:security:2026-12-12T00:00:00Z", json.dumps(
        {"config": {"START": "'2025-01-01T00:00:00Z'", "END_EXCLUSIVE": "'2026-12-01T00:00:00Z'"}}))
    with pytest.raises(SystemExit, match="2025-01-01T00:00:00Z..2026-12-01"):
        D.check_window(db)
    assert D.get_meta(db, "window") is None                              # nothing written


def test_stage4_to_6(db, monkeypatch):
    # 10 merged PRs (#1 Dockerfile, #4-11 uv.lock, #12 files unavailable); the open #2 and
    # closed #3 do not count. Only the 8 touching uv.lock count toward criterion 5.
    monkeypatch.setattr(C, "MIN_BOT_PRS", 8)
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','python',.97,'{}')")
        db.execute("insert into commits(repo_id,window_status,window_median,window_human_median,total_commits,"
                   "human_contributors,contributors_status) values(1,'ok',1,1,500,3,'ok')")
        humans(db, 1)
    def pr(n, state="MERGED", created="2026-01-01T00:00:00Z", login="dependabot"):
        return dict(id="P%d" % n, number=n, title="t", state=state, createdAt=created,
                    mergedAt=created if state == "MERGED" else None,
                    closedAt=None if state == "OPEN" else created, url="https://github.com/a/b/pull/%d" % n,
                    headRefName="dependabot/pip/x-%d" % n, baseRefName="main", body="Bumps x.",
                    labels={"nodes": [{"name": "dependencies"}]},
                    author={"__typename": "Bot", "login": login})
    # Newest first. Open and closed-unmerged PRs count; a PR opened before the window
    # (created 2023-12-31, merged in 2024) does not, and paging stops there.
    pages = {None: [pr(1), pr(2, "OPEN"), pr(3, "CLOSED")] + [pr(n) for n in range(4, 8)],
             "2": [pr(n) for n in range(8, 13)] + [pr(13, created="2023-12-31T23:00:00Z")]}
    class GH:
        def graphql(s, q, v):
            if "pullRequests" in q:
                assert "states:" not in q                 # any state
                assert v["cursor"] != "3"                 # must stop at the old PR
                nxt = {None: "2", "2": "3"}[v["cursor"]]
                return {"node": {"pullRequests": {"pageInfo": {"hasNextPage": True, "endCursor": nxt},
                                                  "nodes": pages[v["cursor"]]}}}, {}
            return {"nodes": [None if i == "P12" else {"id": i, "files": {"pageInfo": {"hasNextPage": False},
                    "nodes": [{"path": "Dockerfile" if i == "P1" else "uv.lock"}]}} for i in v["ids"]]}, {}
        def rest(s, *a, **k): return R(422, {})
    stage4.run(db, GH())
    rows = list(csv.DictReader(open(C.DATA / "bot_prs.csv")))
    assert len(rows) == 12 and [r["ecosystem"] for r in rows].count("python") == 10
    assert list(rows[0]) == stage4.PRS
    assert {r["pr_number"]: r["state"] for r in rows}["2"] == "OPEN"
    assert {r["pr_number"]: r["state"] for r in rows}["3"] == "CLOSED"
    assert "13" not in {r["pr_number"] for r in rows}
    f = list(csv.DictReader(open(C.DATA / "final_repos.csv")))
    assert (f[0]["dependabot_merged"], f[0]["dependabot_merged_python"]) == ("10", "8")
    assert f[0]["bot"] == "dependabot_only" and f[0]["ecosystem"] == "python"
    stage6.run(db)
    with pytest.raises(SystemExit): stage6.run(db)        # never overwrites answers
    monkeypatch.setattr(C, "MIN_BOT_PRS", 9)
    stage4.export(db)
    assert list(csv.DictReader(open(C.DATA / "final_repos.csv"))) == []    # 8 Python merged < 9


def test_client_waits():
    rs = [R(403, {}, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"}),
          R(429, {}, {"retry-after": "7"}), R(502, {}), R(200, {"ok": 1})]
    slept = []
    s = types.SimpleNamespace(headers={}, request=lambda *a, **k: rs.pop(0))
    assert GitHub("t", s, slept.append).rest("/x").json() == {"ok": 1}
    assert 8.0 in slept


def test_graphql_rate_limited():
    rs = [R(200, {"errors": [{"type": "RATE_LIMITED"}]}),
          R(200, {"data": {"r0": None}, "errors": [{"type": "NOT_FOUND", "path": ["r0"]}]})]
    s = types.SimpleNamespace(headers={}, request=lambda *a, **k: rs.pop(0))
    assert GitHub("t", s, lambda x: None).graphql("q") == ({"r0": None}, {"r0": "NOT_FOUND"})


def test_pmap_raises_after_yielding():
    assert sorted(pmap(lambda x: x * 2, range(50))) == [2 * i for i in range(50)]
    def boom(x):
        if x == 5: raise Deadline()
        return x
    with pytest.raises(Deadline): list(pmap(boom, range(1000)))


def test_wait_past_deadline_stops():
    s = types.SimpleNamespace(headers={}, request=lambda *a, **k: R(429, {}, {"retry-after": "3000"}))
    g = GitHub("t", s, lambda x: pytest.fail("must not sleep"))
    g.deadline = time.time() + 60
    with pytest.raises(Deadline): g.rest("/x")


class QuickGH:
    """Every candidate resolves, passes every Stage 2-3 criterion, and has 10 merged uv.lock PRs."""
    def __init__(s, dies_after=None):
        s.remaining, s.deadline, s.left, s.seen = {}, None, dies_after, []
    def pause(s, n): pass
    def rest(s, path, **k):
        if path == "/rate_limit":
            return R(200, {"resources": {x: {"remaining": 5000} for x in ("core", "graphql")}})
        if "search" in path:
            return R(200, {"items": []})
        if path.endswith("/commits"):
            return R(200, [{}], {"Link": '<https://api.github.com/x?per_page=1&page=150>; rel="last"'})
        if path.endswith("/contributors"):
            return R(200, [{"login": "u%d" % i, "type": "User"} for i in range(3)])
        return R(200, [{"total": 2}] * 52)
    def graphql(s, q, v):
        if "history(" in q:
            n = q.count("history(") // 2
            target = {"w%d" % i: {"totalCount": 2} for i in range(n)}
            target.update({"b%d" % i: {"totalCount": 1} for i in range(n)})
            return {"node": {"defaultBranchRef": {"target": target}}}, {}
        if "isFork" in q:
            if s.left is not None:
                if s.left == 0: raise Deadline()
                s.left -= 1
            out = {}
            for i in range(len(v) // 2):
                n = int(v["n%d" % i]); s.seen.append(n)
                out["r%d" % i] = meta(n, "o/%d" % n)
            return out, {}
        if "pullRequests" in q:
            prs = [dict(id="%s-%d" % (v["id"], k), number=k, title="t", state="MERGED",
                        createdAt="2026-01-01T00:00:00Z", mergedAt="2026-01-01T00:00:00Z",
                        closedAt="2026-01-01T00:00:00Z", url="u", baseRefName="main", body="b",
                        labels={"nodes": []},
                        headRefName="dependabot/uv/x-1", author={"__typename": "Bot", "login": "dependabot"})
                   for k in range(10)]
            return {"node": {"pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": prs}}}, {}
        return {"nodes": [{"id": i, "files": {"pageInfo": {"hasNextPage": False},
                "nodes": [{"path": "uv.lock"}]}} for i in v["ids"]]}, {}


def fill(db, n=300):
    with db:
        db.executemany("insert into candidates values(?,?,?,?)",
                       [(i, "o/%d" % i, "dependabot[bot]", 1) for i in range(1, n + 1)])


def test_quick_covers_everything_when_time_allows(db, monkeypatch, capsys):
    monkeypatch.setattr(C, "QUICK_CHUNK", 100)
    fill(db); gh = QuickGH()
    quick.run(db, 30, gh)
    assert sorted(gh.seen) == list(range(1, 301))
    assert len(list(stage4.final_repos(db))) == 300
    assert "Repos not fully checked: 0" in capsys.readouterr().out
    assert len(list(csv.DictReader(open(C.DATA / "manual_check.csv")))) == 50


def test_quick_deadline_then_resume(db, monkeypatch, capsys):
    monkeypatch.setattr(C, "QUICK_CHUNK", 100)
    monkeypatch.setattr(C, "WORKERS", 1)
    fill(db)
    quick.run(db, 30, QuickGH(dies_after=5))
    out = capsys.readouterr().out
    assert "time limit reached" in out and "Run 'quick' again" in out
    quick.run(db, 30, QuickGH())
    assert len(list(stage4.final_repos(db))) == 300


def test_quick_refuses_to_mix_with_full_run(db):
    fill(db); D.set_meta(db, "sample", "all")
    with pytest.raises(SystemExit): quick.run(db, 30, QuickGH())


def test_migrates_merged_only_stage4(tmp_path, monkeypatch, capsys):
    """A state.db from the merged-only Stage 4 keeps its rows aside and rescans."""
    monkeypatch.setattr(C, "DATA", tmp_path)
    old = sqlite3.connect(str(tmp_path / "state.db"))
    old.executescript("""
        CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE repos(repo_id INTEGER PRIMARY KEY, name TEXT);
        CREATE TABLE scans(repo_id INTEGER PRIMARY KEY, status TEXT, collected_at TEXT);
        CREATE TABLE bot_prs(repo_id INT, pr_number INT, node_id TEXT, bot TEXT, created_at TEXT,
          merged_at TEXT, head_ref TEXT, title TEXT, segment TEXT, ecosystem TEXT, files TEXT,
          files_ok INT, PRIMARY KEY(repo_id, pr_number));
        INSERT INTO repos VALUES(1, 'a/b');
        INSERT INTO scans VALUES(1, 'ok', 'x');
        INSERT INTO bot_prs VALUES(1, 5, 'P5', 'dependabot', 'c', 'm', 'h', 't', 's', 'js', '[]', 1);""")
    old.commit(); old.close()
    db = D.connect()
    assert "run stage4" in capsys.readouterr().out
    assert db.execute("SELECT COUNT(*) FROM bot_prs_merged_only").fetchone()[0] == 1
    assert db.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 0        # rescan
    assert db.execute("SELECT COUNT(*) FROM repos").fetchone()[0] == 1        # stages 1-3 kept
    assert "state" in [r[1] for r in db.execute("PRAGMA table_info(bot_prs)")]
    db.close()
    D.connect()                                                               # runs once
    assert capsys.readouterr().out == ""


def test_security_step(db):
    """Reads PRs from bot_prs (no PR downloads), matches advisories locally, exports."""
    from pipeline import security
    from pipeline.advisory_db import LocalAdvisories, index_of
    from pathlib import Path
    fx = json.loads((Path(__file__).parent / "fixtures" / "dependabot_single.json").read_text())
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','js',.97,'{}')")
        db.execute("insert into commits(repo_id,window_status,window_median,window_human_median,total_commits,"
                   "human_contributors,contributors_status) values(1,'ok',1,1,500,3,'ok')")
        humans(db, 1)
        db.execute("insert into scans values(1,'ok','')")
        for n in range(1, 11):     # 10 PRs touching JS and Python files: passes criterion 5
            real = n == 1
            db.execute("insert into bot_prs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, n, "P%d" % n, "dependabot", "MERGED", "2026-06-01T00:00:00Z",
                        "2026-06-02T00:00:00Z", "2026-06-02T00:00:00Z", "u%d" % n,
                        fx["head_ref"] if real else "dependabot/npm_and_yarn/x",
                        "main", fx["title"] if real else "Bump x", fx["body"] if real else "",
                        "", None, "mixed", json.dumps(["package.json", "requirements.txt"]), 1, ""))
    adv = {"id": "GHSA-xxxx-xxxx-xxxx", "aliases": ["CVE-2026-0001"], "summary": "ReDoS",
           "published": "2026-01-01T00:00:00Z", "database_specific": {"severity": "HIGH"},
           "affected": [{"package": {"ecosystem": "npm", "name": "minimatch"},
                         "ranges": [{"type": "ECOSYSTEM",
                                     "events": [{"introduced": "0"}, {"fixed": "11.0.10"}]}]}]}
    lookup = LocalAdvisories(index_of([adv]), "abc123", "2026-12-11T00:00:00Z")
    security.run(db, lookup=lookup)
    rows = {r["pr_number"]: r for r in csv.DictReader(open(C.DATA / "bot_prs.csv"))}
    assert rows["1"]["is_security_pr"] == "1" and rows["1"]["repo"] == "a/b"
    assert rows["2"]["is_security_pr"] == "0"
    pairs = list(csv.DictReader(open(C.DATA / "security_pairs.csv")))
    assert [(p["pr_number"], p["package"], p["severity"], p["counted"]) for p in pairs] == \
        [("1", "minimatch", "high", "1")]
    security.run(db, lookup=lookup)                          # rerun: no duplicates
    assert len(list(csv.DictReader(open(C.DATA / "security_pairs.csv")))) == 1
    meta = json.loads(db.execute("SELECT value FROM meta WHERE key LIKE 'security:%'").fetchone()[0])
    assert "abc123" in meta["advisory_source"]


def test_security_interrupt_still_writes_csvs(db, capsys):
    from pipeline import security
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','js',.97,'{}')")
        db.execute("insert into commits(repo_id,window_status,window_median,window_human_median,total_commits,"
                   "human_contributors,contributors_status) values(1,'ok',1,1,500,3,'ok')")
        humans(db, 1)
        db.execute("insert into scans values(1,'ok','')")
        for n in range(1, 11):
            db.execute("insert into bot_prs values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                       (1, n, "P%d" % n, "dependabot", "MERGED", "2026-06-01T00:00:00Z",
                        "2026-06-02T00:00:00Z", "2026-06-02T00:00:00Z", "u",
                        "dependabot/npm_and_yarn/x", "main", "Bump x", "Bumps [x](y) from 1.0.0 to 1.0.1.",
                        "", None, "mixed", json.dumps(["package.json", "requirements.txt"]), 1, ""))
    class Lookup:
        cache_hits, unparsed = 0, {}
        def affecting(s, *a):
            raise KeyboardInterrupt
        def source(s):
            return "test"
    security.run(db, lookup=Lookup())
    assert "Interrupted after 0 of 1 repos" in capsys.readouterr().out
    assert len(list(csv.DictReader(open(C.DATA / "bot_prs.csv")))) == 10


# --- quick --per-bot ---------------------------------------------------------------------

from pipeline import sampling

RENOVATE = set(range(241, 301))          # repos 241-300 have Renovate PRs, 221-260 both bots


class PerBotGH(QuickGH):
    """Repos in RENOVATE get 10 Renovate PRs, the rest 10 Dependabot PRs."""
    def graphql(s, q, v):
        data, errs = super().graphql(q, v)
        if "pullRequests" in q and int(v["id"][1:]) in RENOVATE:
            for p in data["node"]["pullRequests"]["nodes"]:
                p["author"] = {"__typename": "Bot", "login": "renovate"}
                p["headRefName"] = "renovate/x"
        return data, errs


def fill_two_bots(db):
    rows = [(i, "o/%d" % i, "dependabot[bot]", 1) for i in range(1, 261)]
    rows += [(i, "o/%d" % i, "renovate[bot]", 1) for i in range(221, 301)]
    with db:
        db.executemany("insert into candidates values(?,?,?,?)", rows)


def check_samples_are_prefixes(db):
    orders = sampling.bot_orders(db)
    done = {r[0] for r in db.execute("select repo_id from repos")}
    for b, cur in sampling.cursors(db).items():
        assert set(orders[b][:cur]) <= done          # every repo before the cursor was processed


def test_quick_per_bot_stops_at_target(db, monkeypatch, capsys):
    monkeypatch.setattr(C, "QUICK_CHUNK", 20)
    fill_two_bots(db); gh = PerBotGH()
    assert quick.run(db, 30, gh, per_bot=5) is True
    assert len(gh.seen) < 300                         # stopped early
    final = sampling.annotate(db, list(stage4.final_repos(db)))
    for b in C.BOTS:
        group = [f for f in final if f["bot"] == b + "_only" and f["in_sample"]]
        assert len(group) >= 5 and all(f["sample_position"] for f in group)
    check_samples_are_prefixes(db)
    assert "renovate_only" in capsys.readouterr().out
    rows = list(csv.DictReader(open(C.DATA / "final_repos.csv")))
    assert {"in_sample", "sample_position"} <= set(rows[0])

    # A larger target continues the same orders
    assert quick.run(db, 30, gh, per_bot=12) is True
    check_samples_are_prefixes(db)
    counts = sampling.group_counts(list(stage4.final_repos(db)),
                                   sampling.samples(db, sampling.bot_orders(db)))
    assert min(counts.values()) >= 12


def test_quick_per_bot_stops_when_candidates_run_out(db, monkeypatch, capsys):
    monkeypatch.setattr(C, "QUICK_CHUNK", 50)
    fill_two_bots(db)
    assert quick.run(db, 30, PerBotGH(), per_bot=1000) is True     # nothing left to draw
    assert "Every candidate of dependabot, renovate has been checked" in capsys.readouterr().out
    assert db.execute("select count(*) from repos").fetchone()[0] == 300


def test_quick_per_bot_not_done_while_time_runs_out(db, monkeypatch):
    monkeypatch.setattr(C, "QUICK_CHUNK", 20)
    monkeypatch.setattr(C, "WORKERS", 1)
    fill_two_bots(db)
    assert quick.run(db, 30, PerBotGH(dies_after=3), per_bot=1000) is False


def test_quick_per_bot_builds_on_uniform_prefix(db, monkeypatch):
    monkeypatch.setattr(C, "QUICK_CHUNK", 30)
    fill_two_bots(db)
    order = sampling.shuffled_candidates(db)
    quick.next_chunk(db, order)                       # what an earlier uniform run did
    orders = sampling.bot_orders(db, order)
    sampling.start(db, order, orders)
    first30 = set(order[:30])
    for b, cur in sampling.cursors(db).items():
        assert set(orders[b][:cur]) == first30 & set(orders[b])
    with pytest.raises(SystemExit):                   # uniform mode is refused from now on
        quick.run(db, 30, PerBotGH())


def test_per_bot_refuses_non_prefix_state(db):
    fill_two_bots(db)
    order = sampling.shuffled_candidates(db)
    with db:
        quick.add_repos(db, [order[5]])
    with pytest.raises(SystemExit):
        sampling.start(db, order, sampling.bot_orders(db, order))


def test_priority_alternates_sampled_groups():
    final = [{"repo_id": 1, "bot": "dependabot_only", "in_sample": True, "sample_position": 2},
             {"repo_id": 2, "bot": "dependabot_only", "in_sample": True, "sample_position": 1},
             {"repo_id": 3, "bot": "renovate_only", "in_sample": True, "sample_position": 7},
             {"repo_id": 4, "bot": "both", "in_sample": True},
             {"repo_id": 5, "bot": "renovate_only", "in_sample": False, "sample_position": None}]
    assert [f["repo_id"] for f in sampling.priority(final)] == [2, 3, 1, 4, 5]


# --- criteria added later: created, last commit, total commits ----------------------------

def test_dates_and_commits_criteria():
    from pipeline.classify import utc
    assert utc("2026-06-01T01:00:00+02:00") == "2026-05-31T23:00:00Z"      # offsets normalised
    ok = dict(created_at="2023-12-31T23:59:59Z", last_commit_at="2026-10-30T00:00:00Z")
    assert K.check_repo(0, 0, 10, "python", **ok) == "pass"
    assert K.check_repo(0, 0, 10, "python", "2024-01-01T00:00:00Z", ok["last_commit_at"]) == "created"
    assert K.check_repo(0, 0, 10, "python", ok["created_at"], "2026-10-29T23:59:59Z") == "last_commit"
    assert K.check_repo(0, 0, 10, "python", ok["created_at"], "") == "last_commit"   # empty repo
    assert K.check_repo(0, 0, 10, "python") == "pass"                    # dates not looked up yet


def test_recheck_requeues_old_lookups_and_applies_criteria(db):
    with db:
        db.executemany("insert into repos(repo_id,lookup_name,status,stars,is_fork,is_archived,"
                       "primary_language,languages,total_bytes,verdict,created_at,last_commit_at) "
                       "values(?,?,?,?,0,0,'Python','{\"Python\": 100}',100,'pass',?,?)", [
            (1, "a/old", "done", 50, None, None),                               # before the dates
            (2, "a/young", "done", 50, "2025-03-01T00:00:00Z", "2026-11-01T00:00:00Z"),
            (3, "a/fine", "done", 50, "2019-03-01T00:00:00Z", "2026-11-01T00:00:00Z")])
    stage2.recheck(db)
    got = {r[0]: (r[1], r[2]) for r in db.execute("select repo_id, status, verdict from repos")}
    assert got == {1: ("pending", "pass"), 2: ("done", "created"), 3: ("done", "pass")}


def test_final_repos_need_100_commits(db):
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','python',.97,'{}')")
        db.execute("insert into commits(repo_id,window_status,window_median,window_human_median,total_commits,"
                   "human_contributors,contributors_status) values(1,'ok',1,1,99,3,'ok')")
        humans(db, 1)
        db.execute("insert into scans values(1,'ok','')")
        for n in range(1, 11):
            db.execute("insert into bot_prs(repo_id,pr_number,bot,ecosystem,state) "
                       "values(1,?,'dependabot','python','MERGED')", (n,))
    assert list(stage4.final_repos(db)) == []
    with db:
        db.execute("update commits set total_commits=100")
    assert len(list(stage4.final_repos(db))) == 1


# --- human contributors ------------------------------------------------------------------

def ident(names, emails=(), logins=()):
    return dict(names=list(names), emails=list(emails), logins=list(logins), n_commits=1)


def test_parse_log_keeps_window_by_author_date():
    text = "\n".join(["a\x00Ann\x00ann@x.org\x002024-01-01T00:30:00+01:00",   # 2023-12-31 UTC
                      "b\x00Bob\x00bob@x.org\x002024-01-01T00:00:00Z",
                      "c\x00Cy\x00cy@x.org\x002026-11-30T23:59:59Z",
                      "d\x00Di\x00di@x.org\x002026-12-01T00:00:00Z", "garbage"])
    assert [c[0] for c in KC.parse_log(text)] == ["b", "c"]


def test_identities_merge_by_email_or_name():
    commits = [("1", "Ann Lee", "ann@work.org", ""), ("2", "ann lee", "ann@home.org", ""),   # same name
               ("3", "A. Lee", "ANN@home.org", ""),                                         # same email
               ("4", "Bob", "bob@x.org", ""), ("5", "Bob", "bob@x.org", ""),
               ("6", "dependabot[bot]", "49699333+dependabot[bot]@users.noreply.github.com", "")]
    ids = KC.merge_identities(commits, {"bob@x.org": "bobby"})
    assert [(i["n_commits"], len(i["names"]), len(i["emails"])) for i in ids] == [(3, 3, 2), (2, 1, 1), (1, 1, 1)]
    assert ids[1]["logins"] == ["bobby"] and ids[2]["logins"] == ["dependabot[bot]"]


@pytest.mark.parametrize("i,rule", [
    (ident(["dependabot[bot]"], ["49699333+dependabot[bot]@users.noreply.github.com"]), "bot_account"),
    (ident(["Renovate Bot"], ["bot@renovateapp.com"], ["renovate-bot"]), "login_suffix"),
    (ident(["x"], [], ["deploy_bot"]), "login_suffix"),
    (ident(["github-actions"], ["github-actions@github.com"]), "known_account"),
    (ident(["Mergify"], ["noreply@mergify.io"]), "known_account"),
    (ident(["codecov-io"], [], ["codecov-io"]), "known_account"),
    (ident(["allcontributors[bot]"], ["a@b.c"]), "known_account"),
    (ident(["Release Robot"], ["r@x.org"]), "name_pattern"),
    (ident(["Pavel Pautov"], ["pp@x.org"]), "name_pattern"),     # 'auto' inside a surname: a person
    (ident(["Ann Lee"], ["123+annlee@users.noreply.github.com"], ["annlee"]), None),
])
def test_bot_rules(i, rule):
    assert KC.bot_rule(i) == rule


def test_contributor_verdict_and_manual_review(monkeypatch):
    people = [dict(ident(["P%d" % k]), rule=None) for k in range(2)]
    flagged = dict(ident(["Pavel Pautov"]), rule="name_pattern")
    bot = dict(ident(["ci-bot"]), rule="login_suffix")
    assert KC.verdict(people + [bot], {}) == ("fail", 2, 0)
    assert KC.verdict(people + [flagged], {}) == ("review", 2, 1)       # waits for a decision
    assert KC.verdict(people + [flagged], {"pavel pautov": "human"}) == ("pass", 3, 0)
    assert KC.verdict(people + [flagged], {"pavel pautov": "bot"}) == ("fail", 2, 0)
    assert KC.verdict(people + [dict(ident(["P2"]), rule=None)], {}) == ("pass", 3, 0)


def test_load_decisions(tmp_path):
    f = tmp_path / "d.csv"
    f.write_text("name,decision,emails\nPavel  Pautov,Human,x\nRelease Robot,bot,\nUndecided,,\n")
    assert KC.load_decisions(f) == {"pavel pautov": "human", "release robot": "bot"}
    f.write_text("name,decision\nX,maybe\n")
    with pytest.raises(SystemExit): KC.load_decisions(f)
    assert KC.load_decisions(tmp_path / "missing.csv") == {}


def test_logins_from_one_commit_per_email():
    asked = []
    def graphql(q, v):
        asked.append(q.count("object(oid"))
        return {"node": {"c0": {"author": {"user": {"login": "ann"}}}, "c1": {"author": {"user": None}}}}, {}
    commits = [("s1", "Ann", "Ann@x.org", ""), ("s2", "Ann", "ann@x.org", ""), ("s3", "Bot", "b@x.org", "")]
    assert KC.fetch_logins(types.SimpleNamespace(graphql=graphql), "N", commits) == {"ann@x.org": "ann"}
    assert asked == [2]


def test_stage3_contributors_only_for_repos_passing_commit_criteria(db, monkeypatch):
    with db:
        db.executemany("insert into repos(repo_id,name,node_id,verdict) values(?,?,?,'pass')",
                       [(1, "a/ok", "N1"), (2, "a/quiet", "N2")])
        db.executemany("insert into commits(repo_id,status,window_status,window_median,window_human_median,"
                       "window_weeks,total_commits) values(?,'ok','ok',1,?,'[1]',500)", [(1, 1), (2, 0)])
    cloned = []
    log = AUTHORS + [("s9", "Ann Robot", "r@x.org", "2025-01-01T00:00:00Z"),
                     ("s8", "github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com",
                      "2025-01-01T00:00:00Z")]
    monkeypatch.setattr(KC, "git_log", lambda name, timeout=None: (cloned.append(name), ("ok", log))[1])
    stage3.count_contributors(db, None)
    assert cloned == ["a/ok"]
    row = db.execute("select * from commits where repo_id=1").fetchone()
    assert (row["contributors_status"], row["human_contributors"], row["review_contributors"]) == ("ok", 3, 1)
    rules = sorted(str(r[0]) for r in db.execute("select rule from contributors where repo_id=1"))
    assert rules == ["None", "None", "None", "bot_account", "name_pattern"]
    stage3.count_contributors(db, None)
    assert cloned == ["a/ok"]                                            # not cloned again


def test_final_repos_need_more_than_2_human_contributors(db, monkeypatch):
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','python',.97,'{}')")
        db.execute("insert into commits(repo_id,window_status,window_median,window_human_median,total_commits,"
                   "human_contributors,review_contributors,contributors_status) values(1,'ok',1,1,500,2,1,'ok')")
        db.execute("insert into scans values(1,'ok','')")
        for n in range(1, 11):
            db.execute("insert into bot_prs(repo_id,pr_number,bot,ecosystem,state) "
                       "values(1,?,'dependabot','python','MERGED')", (n,))
    humans(db, 1, 2, [dict(names=["Ann Robot"], emails=["r@x.org"], logins=[], n_commits=4, rule="name_pattern")])
    waiting = []
    assert list(stage4.final_repos(db, {}, waiting)) == [] and waiting[0][0] == "a/b"
    stage4.export(db)
    [r] = csv.DictReader(open(C.DATA / "contributors_to_review.csv"))
    assert (r["name"], r["decision"], r["decides_repos"], r["n_commits"]) == ("Ann Robot", "", "a/b", "4")
    (C.DATA / KC.DECISIONS).write_text("name,decision\nAnn Robot,human\n")
    [f] = stage4.final_repos(db)
    assert f["human_contributors"] == 3
    (C.DATA / KC.DECISIONS).write_text("name,decision\nann robot,bot\n")
    assert list(stage4.final_repos(db)) == []


def test_client_waits_out_a_lost_connection(monkeypatch):
    import requests
    def session(n_fail):
        calls = {"n": 0}
        def request(*a, **k):
            calls["n"] += 1
            if calls["n"] <= n_fail:
                raise requests.ConnectionError("Failed to resolve 'api.github.com'")
            return R(200, {"ok": 1})
        return types.SimpleNamespace(headers={}, request=request)
    slept = []
    g = GitHub("t", session(12), slept.append)          # more failures than the old 6 retries
    assert g.rest("/x").json() == {"ok": 1} and len(slept) == 12
    monkeypatch.setattr(C, "NETWORK_PATIENCE", -1)      # gave up waiting
    with pytest.raises(requests.ConnectionError):
        GitHub("t", session(99), lambda s: None).rest("/x")
