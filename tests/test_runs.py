"""Each run writes to its own folder under data/runs/ and never overwrites another run."""
import json
import sys

from pipeline import config as C
from pipeline import __main__ as M
from pipeline import stage4


def test_write_goes_to_run_folder_and_find_output_picks_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DATA", tmp_path)
    monkeypatch.setattr(C, "OUT", None)
    stage4.write("recall_sample.csv", ["a"], [{"a": 0}])           # no run folder: data/
    assert stage4.find_output("recall_sample.csv") == tmp_path / "recall_sample.csv"
    for stamp in ("20261211T010000Z_quick", "20261212T010000Z_security"):
        monkeypatch.setattr(C, "OUT", tmp_path / "runs" / stamp)
        stage4.write("recall_sample.csv", ["a"], [{"a": stamp}])
    assert stage4.find_output("recall_sample.csv") == \
        tmp_path / "runs" / "20261212T010000Z_security" / "recall_sample.csv"
    assert (tmp_path / "recall_sample.csv").read_text().splitlines()[1] == "0"    # untouched
    assert stage4.find_output("manual_check.csv") is None


def test_start_run_folder_never_reuses_a_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(C, "DATA", tmp_path)
    monkeypatch.setattr(C, "OUT", None)
    monkeypatch.setattr(sys, "stdout", sys.stdout)                 # restored after the test
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    monkeypatch.setattr(M.time, "strftime", lambda *a: "20261211T120000Z")
    M.start_run_folder("security", {"command": "security", "require_cve": False})
    first = C.OUT
    print("hello")
    M.start_run_folder("security", {"command": "security", "require_cve": False})
    assert first.name == "20261211T120000Z_security"
    assert C.OUT.name == "20261211T120000Z_security_2"
    assert json.loads((first / "run.json").read_text())["arguments"] == {"require_cve": False}
    assert "hello" in (first / "run.log").read_text()
