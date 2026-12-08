import csv, json, types
import pytest
from pipeline import config as C, classify as K, db as D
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
    return D.connect(":memory:")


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
    assert K.in_window("2025-01-01T00:00:00Z") and K.in_window("2026-11-30T23:59:59Z")
    assert not K.in_window("2024-12-31T23:59:59Z") and not K.in_window("2026-12-01T00:00:00Z")


def test_share_sums_js_and_ts():
    assert K.language_share("TypeScript", {"TypeScript": 60, "JavaScript": 35, "CSS": 5}, 100) == ("js", .95)
    assert K.check_repo(0, 0, 10, "js", .90) == "pass"
    assert K.check_repo(0, 0, 10, "js", .899) == "language_share"
    assert K.check_repo(0, 0, 9, "js", 1) == "stars"
    assert K.language_share("Go", {"Go": 1}, 1)[0] is None


def test_criterion5_is_per_bot():
    assert K.criterion5([("dependabot", "js")] * 9 + [("renovate", "js")] * 9)[0] is None
    assert K.criterion5([("dependabot", "js")] * 10 + [("renovate", "other")] * 50)[0] == "dependabot_only"
    assert K.criterion5([("dependabot", "python")] * 10 + [("renovate", "mixed")] * 10)[0] == "both"


def test_segments():
    assert K.dependabot_segment("dependabot/npm_and_yarn/a/b-1") == "npm_and_yarn"
    assert K.dependabot_segment("dependabot-pip-x-1") == "(custom-separator)"


def test_months():
    m = stage1.expected_months()
    assert len(m) == 23 and m[0] == "202501" and m[-1] == "202611"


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


def test_stage3_202(db):
    with db:
        db.execute("insert into repos(repo_id,name,verdict) values(1,'a/b','pass')")
    rs = [R(202, {}), R(200, [{"total": 1}] * 26 + [{"total": 0}] * 25 + [{"total": 5}])]
    stage3.run(db, types.SimpleNamespace(rest=lambda p: rs.pop(0), pause=lambda s: None))
    assert tuple(db.execute("select status, median from commits").fetchone()) == ("ok", 1)


def test_stage4_to_6(db):
    with db:
        db.execute("insert into repos(repo_id,node_id,name,verdict,status,ecosystem,language_share,languages) "
                   "values(1,'N','a/b','pass','done','python',.97,'{}')")
        db.execute("insert into commits values(1,'ok',1,'[]','')")
    def pr(n, upd="2026-01-01T00:00:00Z", merged="2026-01-01T00:00:00Z", login="dependabot"):
        return dict(id="P%d" % n, number=n, title="t", createdAt="c", mergedAt=merged, updatedAt=upd,
                    headRefName="dependabot/pip/x-%d" % n, author={"__typename": "Bot", "login": login})
    pages = {None: [pr(n) for n in range(1, 8)], "2": [pr(n) for n in range(8, 13)] +
             [pr(13, "2024-01-01T00:00:00Z", "2024-01-01T00:00:00Z")]}
    class GH:
        def graphql(s, q, v):
            if "pullRequests" in q:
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
    f = list(csv.DictReader(open(C.DATA / "final_repos.csv")))
    assert f[0]["bot"] == "dependabot_only" and f[0]["ecosystem"] == "python"
    stage6.run(db)
    with pytest.raises(SystemExit): stage6.run(db)        # never overwrites answers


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
    """Every candidate resolves, passes criteria 1-4, and has 10 uv.lock PRs."""
    def __init__(s, dies_after=None):
        s.remaining, s.deadline, s.left, s.seen = {}, None, dies_after, []
    def pause(s, n): pass
    def rest(s, path, **k):
        if path == "/rate_limit":
            return R(200, {"resources": {x: {"remaining": 5000} for x in ("core", "graphql")}})
        if "search" in path:
            return R(200, {"items": []})
        return R(200, [{"total": 2}] * 52)
    def graphql(s, q, v):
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
            prs = [dict(id="%s-%d" % (v["id"], k), number=k, title="t", createdAt="c",
                        mergedAt="2026-01-01T00:00:00Z", updatedAt="2026-01-01T00:00:00Z",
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
