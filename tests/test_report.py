"""Report Composer: export gate, contents, ordering, escalation, and file safety."""

import json
import shutil
from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.evaluation_run import evaluate_run
from dfa_assistant.intake import RunRequest, register
from dfa_assistant.report import ExportRefused, _inside, compose, export, render_html
from dfa_assistant.states import HaltReason, RunState, TransitionError
from dfa_assistant.store import RunStore
from dfa_assistant.truth import load_ground_truth

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def fixture(manifest, fid):
    return next(f for f in manifest["fixtures"] if f["id"] == fid)


def evaluated(store, fx, folder=None):
    folder = folder or ROOT / "fixtures" / fx["id"]
    req = RunRequest(folder=folder, driver_class=fx["driver_class"], medical_variance=fx["medical_variance"],
                     evaluation_date="2026-06-15", rule_set_path=ROOT / "rulesets" / "v1.yaml",
                     driver_ref=fx["id"])
    run_id = register(store, req, today=date(2026, 6, 15))
    load_ground_truth(store, run_id, fx)
    evaluate_run(store, run_id)
    return run_id


def scripted_review(store, run_id, reject=()):
    """Stand-in for the Review Workbench: accept every live finding except those named, which are rejected."""
    with store.conn:
        for f in store.findings(run_id):
            action = "reject" if f.rule_id in reject else "accept"
            store.conn.execute("UPDATE findings SET status = ? WHERE finding_id = ?",
                               ("rejected" if action == "reject" else "accepted", f.finding_id))
            store.conn.execute("INSERT INTO review_actions (run_id, item_kind, item_id, action, reason, reviewer, at) "
                               "VALUES (?, 'finding', ?, ?, ?, 'test', 't')",
                               (run_id, f.finding_id, action, "scripted rejection" if action == "reject" else None))
    store.advance(run_id, RunState.REVIEWED)


# ---- export gate (CP5) ---------------------------------------------------------------

def test_export_refused_while_findings_are_candidates(store, manifest, tmp_path):
    run_id = evaluated(store, fixture(manifest, "sc01-control"))
    with pytest.raises(ExportRefused) as info:
        export(store, run_id, tmp_path / "reports")
    assert "not reviewed" in str(info.value)
    assert sum("is still a candidate" in p for p in info.value.problems) == 7  # every open item is listed
    assert not (tmp_path / "reports").exists()


def test_export_writes_html_and_json_named_by_run_and_ends_the_run(store, manifest, tmp_path):
    run_id = evaluated(store, fixture(manifest, "sc02a-noncdl-medical-expired"))
    scripted_review(store, run_id)
    html_path, json_path = export(store, run_id, tmp_path / "reports")
    assert (html_path.name, json_path.name) == (f"{run_id}.html", f"{run_id}.json")
    assert store.current_state(run_id) is RunState.EXPORTED
    assert json.loads(json_path.read_text(encoding="utf-8")) == compose(store, run_id)
    with pytest.raises(ExportRefused, match="exported, not reviewed"):
        export(store, run_id, tmp_path / "reports")  # Exported is terminal


# ---- contents ------------------------------------------------------------------------

def test_escalation_comes_first_names_the_driver_and_matches_ground_truth(store, manifest):
    for fx in manifest["fixtures"]:
        run_id = evaluated(store, fx)
        scripted_review(store, run_id)
        rep = compose(store, run_id)
        assert sorted(e["rule_id"] for e in rep["escalation"]) == sorted(fx["escalation"]), fx["id"]
        assert all(e["driver_ref"] == fx["id"] and e["action_required"].startswith("Do not dispatch")
                   for e in rep["escalation"])
        severities = [f["severity"] for f in rep["findings"]]
        assert severities == sorted(severities, key=lambda s: s != "disqualifying"), fx["id"]
        assert list(rep) .index("escalation") < list(rep).index("findings")


def test_every_presented_finding_is_traceable(store, manifest):
    """NFR-04 / FR-11 / FR-12: citation on every finding; a source file and page where a document exists."""
    for fx in manifest["fixtures"]:
        run_id = evaluated(store, fx)
        scripted_review(store, run_id)
        rep = compose(store, run_id)
        for f in rep["findings"] + rep["satisfied"]:
            assert f["citation"].startswith("49 CFR § 391."), f
            assert f["statement"] and f["required_item"]
            if f["outcome"] in ("satisfied", "out_of_date"):
                assert f["sources"] and all(s["page"] == 1 for s in f["sources"]), f
            if f["outcome"] == "unreadable":
                assert [s["file"] for s in f["sources"]] and f["severity"] == "recordkeeping"
        expected_unreadable = sorted(fx.get("unreadable_findings", []))
        assert sorted(s["file"] for f in rep["findings"] if f["outcome"] == "unreadable"
                      for s in f["sources"]) == expected_unreadable, fx["id"]


def test_satisfied_items_and_superseded_documents_are_listed(store, manifest):
    run_id = evaluated(store, fixture(manifest, "sup-expired-and-current-medical"))
    scripted_review(store, run_id)
    rep = compose(store, run_id)
    med = next(f for f in rep["satisfied"] if f["rule_id"] == "RS-06")
    assert (med["governing"], med["superseded"]) == ("medical-certificate.png", ["medical-certificate-old.png"])
    assert rep["findings"] == [] and rep["escalation"] == []


def test_rejected_findings_are_left_out_and_counted(store, manifest):
    run_id = evaluated(store, fixture(manifest, "sc03-mixed-deficiencies"))
    scripted_review(store, run_id, reject={"RS-05"})
    rep = compose(store, run_id)
    assert "RS-05" not in [f["rule_id"] for f in rep["findings"] + rep["satisfied"]]
    assert rep["review_summary"]["findings_rejected_not_shown"] == 1
    assert rep["review_summary"]["actions"]["finding"]["reject"] == 1


def test_run_record_names_rule_set_model_and_ground_truth_origin(store, manifest):
    run_id = evaluated(store, fixture(manifest, "sc01-control"))
    scripted_review(store, run_id)
    run = compose(store, run_id)["run"]
    assert (run["rule_set"]["id"], run["rule_set"]["version"]) == ("cfr49-391.51-interstate-property", "1")
    assert run["ground_truth_values"] > 0 and run["evaluation_round"] == 1


def test_unmatched_documents_are_listed(store, manifest):
    run_id = evaluated(store, fixture(manifest, "cls-noncdl-entered-as-cdl"))
    scripted_review(store, run_id)
    assert sorted(compose(store, run_id)["unmatched"]) == ["medical-certificate.png", "registry-note.png"]


# ---- HTML --------------------------------------------------------------------------------

def test_html_shows_escalation_before_findings_and_flags_ground_truth(store, manifest):
    run_id = evaluated(store, fixture(manifest, "sc02a-noncdl-medical-expired"))
    scripted_review(store, run_id)
    page = render_html(compose(store, run_id))
    assert page.index("Escalation: disqualifying conditions (1)") < page.index("Findings by severity")
    assert "ground-truth test harness" in page and "not a qualification decision" in page


def test_html_escapes_document_text(store, manifest):
    run_id = evaluated(store, fixture(manifest, "sc01-control"))
    scripted_review(store, run_id)
    rep = compose(store, run_id)
    rep["run"]["driver_ref"] = "<script>alert(1)</script>"
    page = render_html(rep)
    assert "<script>" not in page and "&lt;script&gt;" in page


# ---- exception paths ------------------------------------------------------------------------

def test_source_changed_before_export_voids_the_run(store, manifest, tmp_path):
    fx = fixture(manifest, "sc01-control")
    folder = tmp_path / fx["id"]
    shutil.copytree(ROOT / "fixtures" / fx["id"], folder)
    run_id = evaluated(store, fx, folder=folder)
    scripted_review(store, run_id)
    (folder / "application.png").write_bytes(b"replaced")
    with pytest.raises(ExportRefused, match="application.png: changed since intake"):
        export(store, run_id, tmp_path / "reports")
    last = store.state_history(run_id)[-1]
    assert (last.state, last.halt_reason) == (RunState.HALTED, HaltReason.CHECKSUM_CHANGED)
    with pytest.raises(TransitionError, match="voided"):
        store.resume(run_id)
    assert not (tmp_path / "reports").exists()


@pytest.mark.parametrize("name", ["../escape.json", "sub/x.json", "/tmp/abs.json"])
def test_writes_outside_the_report_directory_are_refused(tmp_path, name):
    with pytest.raises(ExportRefused, match="outside the report directory"):
        _inside(tmp_path, name)
