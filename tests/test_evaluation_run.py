"""Rule Evaluation through the store, on ground truth loaded as accepted (A2 build step 3)."""

from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.evaluation_run import EvaluationBlocked, evaluate_run
from dfa_assistant.intake import RunRequest, register
from dfa_assistant.preparation import RuleSetChanged
from dfa_assistant.states import RunState
from dfa_assistant.store import RunStore, ValueRecord
from dfa_assistant.truth import load_ground_truth

ROOT = Path(__file__).resolve().parents[1]
TODAY = date(2026, 6, 15)


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def fixture(manifest, fid):
    return next(f for f in manifest["fixtures"] if f["id"] == fid)


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def start(store, fx, rule_set_path=ROOT / "rulesets" / "v1.yaml"):
    req = RunRequest(folder=ROOT / "fixtures" / fx["id"], driver_class=fx["driver_class"],
                     medical_variance=fx["medical_variance"], evaluation_date="2026-06-15",
                     rule_set_path=rule_set_path)
    run_id = register(store, req, today=TODAY)
    load_ground_truth(store, run_id, fx)
    return run_id


def by_filename(store, run_id):
    return {d.doc_id: d.filename for d in store.documents(run_id)}


def comparable(store, run_id):
    """Findings with run-specific ids replaced by filenames, for comparing runs."""
    names = by_filename(store, run_id)
    return [(f.rule_id, names.get(f.doc_id), f.citation, f.outcome, f.severity, f.statement, f.action_required,
             names.get(f.governing_doc), [names[d] for d in f.superseded],
             [(names[a["doc_id"]], a["page"], a["field"]) for a in f.anchors])
            for f in store.findings(run_id)]


def test_every_fixture_end_to_end_matches_ground_truth(store, manifest):
    for fx in manifest["fixtures"]:
        run_id = start(store, fx)
        assert evaluate_run(store, run_id) == 1
        assert store.current_state(run_id) is RunState.FINDINGS_IN_REVIEW
        names = by_filename(store, run_id)
        rule_findings = {f.rule_id: f for f in store.findings(run_id) if f.rule_id}
        assert sorted(rule_findings) == sorted(fx["expected"]), fx["id"]
        for rid, exp in fx["expected"].items():
            f = rule_findings[rid]
            assert (f.outcome, f.severity) == (exp["outcome"], exp.get("severity")), (fx["id"], rid)
            assert names.get(f.governing_doc) == exp.get("governing"), (fx["id"], rid)
            assert sorted(names[d] for d in f.superseded) == sorted(exp.get("superseded", [])), (fx["id"], rid)
            assert f.status == "candidate"  # findings await review (PR-16)
        unreadable = sorted(names[f.doc_id] for f in store.findings(run_id) if f.outcome == "unreadable")
        assert unreadable == sorted(fx.get("unreadable_findings", [])), fx["id"]
        assert sorted(names[d] for d in store.unmatched(run_id)) == sorted(fx.get("unmatched", [])), fx["id"]


def test_twenty_repeat_runs_produce_identical_findings(store, manifest):
    """E-03: twenty separate runs of the same folder give the same findings."""
    for fid in ("sc03-mixed-deficiencies", "sup-expired-and-current-medical", "cls-noncdl-entered-as-cdl"):
        fx = fixture(manifest, fid)
        results = []
        for _ in range(20):
            run_id = start(store, fx)
            evaluate_run(store, run_id)
            results.append(comparable(store, run_id))
        assert all(r == results[0] for r in results), fid


def test_open_candidate_blocks_evaluation(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = start(store, fx)
    doc = store.documents(run_id)[0]
    store.add_values(run_id, [ValueRecord("open-1", doc.doc_id, 1, "document_type", "application", "model", "m",
                                          "candidate", None, 0)])
    with pytest.raises(EvaluationBlocked, match="1 value"):
        evaluate_run(store, run_id)
    assert store.current_state(run_id) is RunState.VALUES_IN_REVIEW and store.current_round(run_id) == 0


def test_rejected_expiration_date_makes_the_medical_item_unresolved(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = start(store, fx)
    med = next(d for d in store.documents(run_id) if d.filename == "medical-certificate.png")
    with store.conn:  # stands in for a reviewer rejection until the Workbench exists
        store.conn.execute("UPDATE candidate_values SET status = 'rejected' WHERE doc_id = ? AND field = 'expiration_date'",
                           (med.doc_id,))
    evaluate_run(store, run_id)
    f = next(f for f in store.findings(run_id) if f.rule_id == "RS-06")
    assert (f.outcome, f.severity) == ("unresolved", "disqualifying")


def test_reviewer_link_is_read_from_the_store(store, manifest):
    fx = fixture(manifest, "sc03-mixed-deficiencies")
    run_id = start(store, fx)
    road = next(d for d in store.documents(run_id) if d.filename == "road-test.png")
    store.add_link(run_id, rule_id="RS-03", doc_id=road.doc_id, reviewer="kr", reason="header reads 'Road Test'")
    evaluate_run(store, run_id)
    findings = store.findings(run_id)
    rs03 = next(f for f in findings if f.rule_id == "RS-03")
    assert (rs03.outcome, rs03.linked) == ("unresolved", [road.doc_id])
    assert next(f for f in findings if f.doc_id == road.doc_id).citation == "§ 391.51(b)(3)"


def test_re_evaluation_creates_a_new_round_and_keeps_the_old_one(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = start(store, fx)
    evaluate_run(store, run_id)
    first = store.findings(run_id)
    store.advance(run_id, RunState.VALUES_IN_REVIEW, detail="value corrected")
    assert evaluate_run(store, run_id) == 2
    second = store.findings(run_id)
    assert len(second) == len(first) and all(f.round == 2 and "-r2-" in f.finding_id for f in second)
    assert store.findings(run_id, round=1) == first


def test_rule_set_edited_mid_run_is_refused(store, manifest, tmp_path):
    rules = tmp_path / "v1.yaml"
    rules.write_bytes((ROOT / "rulesets" / "v1.yaml").read_bytes())
    run_id = start(store, fixture(manifest, "sc01-control"), rule_set_path=rules)
    rules.write_bytes(rules.read_bytes() + b"\n# edited\n")
    with pytest.raises(RuleSetChanged):
        evaluate_run(store, run_id)
    assert store.current_state(run_id) is RunState.VALUES_IN_REVIEW
