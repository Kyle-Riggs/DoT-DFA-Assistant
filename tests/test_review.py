"""Review service: ordering, atomic logged actions, corrections, rounds, links, and refusals."""

import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.intake import RunRequest, register
from dfa_assistant.review import (
    ReviewError,
    accept_finding,
    accept_value,
    correct_finding,
    correct_value,
    finish_review,
    link_unreadable,
    reject_finding,
    reject_value,
    review_queue,
)
from dfa_assistant.states import RunState
from dfa_assistant.store import RunStore
from dfa_assistant.truth import load_ground_truth

ROOT = Path(__file__).resolve().parents[1]
R = "kr"


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def start(store, manifest, fid):
    fx = next(f for f in manifest["fixtures"] if f["id"] == fid)
    req = RunRequest(folder=ROOT / "fixtures" / fid, driver_class=fx["driver_class"],
                     medical_variance=fx["medical_variance"], evaluation_date="2026-06-15",
                     rule_set_path=ROOT / "rulesets" / "v1.yaml")
    run_id = register(store, req, today=date(2026, 6, 15))
    load_ground_truth(store, run_id, fx, as_candidates=True)
    return run_id


def value_of(store, run_id, filename, field, status=None):
    doc = next(d for d in store.documents(run_id) if d.filename == filename)
    return next(v for v in store.values(run_id) if v.doc_id == doc.doc_id and v.field == field
                and (status is None or v.status == status))


def accept_all_values(store, run_id):
    for item in review_queue(store, run_id):
        accept_value(store, run_id, item.item_id, reviewer=R)


def finding(store, run_id, rule_id):
    return next(f for f in store.findings(run_id) if f.rule_id == rule_id)


# ---- normal path -------------------------------------------------------------------

def test_full_review_values_then_findings_then_finish(store, manifest):
    run_id = start(store, manifest, "sc02a-noncdl-medical-expired")
    values = review_queue(store, run_id)
    assert all(i.kind == "value" for i in values)
    accept_all_values(store, run_id)
    # the last accepted value triggered evaluation automatically (A2 7.6)
    assert store.current_state(run_id) is RunState.FINDINGS_IN_REVIEW and store.current_round(run_id) == 1
    findings = review_queue(store, run_id)
    assert findings[0].label == "RS-06: out_of_date (disqualifying)"  # disqualifying first (PR-16)
    for item in findings:
        accept_finding(store, run_id, item.item_id, reviewer=R)
    finish_review(store, run_id)
    assert store.current_state(run_id) is RunState.REVIEWED
    log = store.review_log(run_id)
    assert len(log) == len(values) + len(findings)
    assert all(e["reviewer"] == R and e["at"] for e in log)  # NFR-06


def test_value_queue_orders_by_file_with_document_type_first(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    labels = [i.label for i in review_queue(store, run_id)]
    assert labels[:2] == ["annual-review.png: document_type", "annual-review.png: review_date"]
    assert labels == sorted(labels, key=lambda l: (l.split(":")[0], "document_type" not in l, l))


# ---- corrections ---------------------------------------------------------------------

def test_correction_keeps_the_original_and_logs_both_values(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    old = value_of(store, run_id, "medical-certificate.png", "expiration_date")
    new_id = correct_value(store, run_id, old.value_id, "2026-02-15", reason="misread year", reviewer=R)
    accept_all_values(store, run_id)
    assert value_of(store, run_id, "medical-certificate.png", "expiration_date", "corrected").value == "2027-01-20"
    new = next(v for v in store.values(run_id) if v.value_id == new_id)
    assert (new.value, new.origin, new.status, new.replaces) == ("2026-02-15", "reviewer", "accepted", old.value_id)
    entry = next(e for e in store.review_log(run_id) if e["action"] == "correct")
    assert (entry["prior_value"], entry["new_value"], entry["reason"]) == ("2027-01-20", "2026-02-15", "misread year")
    assert finding(store, run_id, "RS-06").outcome == "out_of_date"  # FR-14: the report reflects the correction


def test_correcting_a_value_after_evaluation_starts_a_new_round(store, manifest):
    run_id = start(store, manifest, "sc02a-noncdl-medical-expired")
    accept_all_values(store, run_id)
    first = store.findings(run_id)
    assert finding(store, run_id, "RS-06").outcome == "out_of_date"
    med = value_of(store, run_id, "medical-certificate.png", "expiration_date", "accepted")
    correct_value(store, run_id, med.value_id, "2027-02-15", reason="renewal date on page 1", reviewer=R)
    assert store.current_state(run_id) is RunState.FINDINGS_IN_REVIEW and store.current_round(run_id) == 2
    assert finding(store, run_id, "RS-06").outcome == "satisfied"
    assert store.findings(run_id, round=1) == first  # PR-18: the earlier round stays in the store
    states = [e.state for e in store.state_history(run_id)][-3:]
    assert states == [RunState.FINDINGS_IN_REVIEW, RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW]


@pytest.mark.parametrize("field,new,message", [
    ("expiration_date", "01/20/2027", "not a valid YYYY-MM-DD"),
    ("expiration_date", "2027-01-20", "same as the current one"),
    ("document_type", "drivers_license", "not a document type"),
])
def test_bad_corrections_are_refused_and_change_nothing(store, manifest, field, new, message):
    run_id = start(store, manifest, "sc01-control")
    v = value_of(store, run_id, "medical-certificate.png", field)
    with pytest.raises(ReviewError, match=message):
        correct_value(store, run_id, v.value_id, new, reason="x", reviewer=R)
    assert store.review_log(run_id) == [] and value_of(store, run_id, "medical-certificate.png", field).status == "candidate"


def test_correction_to_a_field_not_declared_for_the_type_is_refused(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    doc_type = value_of(store, run_id, "annual-review.png", "document_type")
    review_date = value_of(store, run_id, "annual-review.png", "review_date")
    correct_value(store, run_id, doc_type.value_id, "medical_examiner_certificate", reason="it is a med cert",
                  reviewer=R)
    # review_date is declared for annual_review_note, not for medical_examiner_certificate
    with pytest.raises(ReviewError, match="not a declared date field"):
        correct_value(store, run_id, review_date.value_id, "2026-03-01", reason="x", reviewer=R)


# ---- rejections and links ----------------------------------------------------------------

def test_rejected_value_goes_to_the_unresolved_set_and_the_item_is_unresolved(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    v = value_of(store, run_id, "medical-certificate.png", "expiration_date")
    reject_value(store, run_id, v.value_id, reason="date obscured by stamp", reviewer=R)
    accept_all_values(store, run_id)
    assert finding(store, run_id, "RS-06").outcome == "unresolved"
    [entry] = store.unresolved(run_id)
    assert (entry.reason, entry.affected_item, entry.detail) == ("value_rejected", "expiration_date", "date obscured by stamp")


def test_linking_an_unreadable_file_during_findings_review_re_evaluates(store, manifest):
    run_id = start(store, manifest, "sc03-mixed-deficiencies")
    accept_all_values(store, run_id)
    assert finding(store, run_id, "RS-03").outcome == "missing"
    road = next(d for d in store.documents(run_id) if d.filename == "road-test.png")
    link_unreadable(store, run_id, road.doc_id, "RS-03", reason="header reads Road Test", reviewer=R)
    assert store.current_round(run_id) == 2 and finding(store, run_id, "RS-03").outcome == "unresolved"
    with pytest.raises(ReviewError, match="already linked"):
        link_unreadable(store, run_id, road.doc_id, "RS-01", reason="x", reviewer=R)


def test_link_refused_for_readable_documents_and_inapplicable_items(store, manifest):
    run_id = start(store, manifest, "sc03-mixed-deficiencies")
    docs = {d.filename: d.doc_id for d in store.documents(run_id)}
    with pytest.raises(ReviewError, match="only an unreadable document"):
        link_unreadable(store, run_id, docs["mvr-hire.png"], "RS-03", reason="x", reviewer=R)
    with pytest.raises(ReviewError, match="not a required item"):
        link_unreadable(store, run_id, docs["road-test.png"], "RS-07", reason="x", reviewer=R)  # CDL-only


# ---- finding actions ------------------------------------------------------------------------

def test_finding_correction_changes_only_severity_and_action(store, manifest):
    run_id = start(store, manifest, "sc03-mixed-deficiencies")
    accept_all_values(store, run_id)
    f = finding(store, run_id, "RS-05")
    correct_finding(store, run_id, f.finding_id, severity="recordkeeping",
                    action_required="Complete the annual review this week.", reason="carrier policy", reviewer=R)
    g = finding(store, run_id, "RS-05")
    assert (g.status, g.outcome, g.citation, g.action_required) == (
        "corrected", f.outcome, f.citation, "Complete the annual review this week.")
    entry = store.review_log(run_id)[-1]
    assert json.loads(entry["prior_value"])["status"] == "candidate"
    sat = finding(store, run_id, "RS-02")
    with pytest.raises(ReviewError, match="satisfied finding"):
        correct_finding(store, run_id, sat.finding_id, severity="recordkeeping", action_required="x",
                        reason="x", reviewer=R)


def test_rejected_finding_is_kept_but_marked(store, manifest):
    run_id = start(store, manifest, "sc03-mixed-deficiencies")
    accept_all_values(store, run_id)
    f = finding(store, run_id, "RS-01")
    reject_finding(store, run_id, f.finding_id, reason="application is in the HR system", reviewer=R)
    assert finding(store, run_id, "RS-01").status == "rejected"


def test_finish_refused_while_findings_are_open(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    accept_all_values(store, run_id)
    with pytest.raises(ReviewError, match="7 finding"):
        finish_review(store, run_id)


# ---- refusals -----------------------------------------------------------------------------

def test_reason_and_reviewer_are_required(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    v = review_queue(store, run_id)[0]
    with pytest.raises(ReviewError, match="a reason is required"):
        reject_value(store, run_id, v.item_id, reason="  ", reviewer=R)
    with pytest.raises(ReviewError, match="reviewer is required"):
        accept_value(store, run_id, v.item_id, reviewer="")
    assert store.review_log(run_id) == []


def test_actions_out_of_state_or_twice_are_refused(store, manifest):
    run_id = start(store, manifest, "sc01-control")
    v = review_queue(store, run_id)[0]
    accept_value(store, run_id, v.item_id, reviewer=R)
    with pytest.raises(ReviewError, match="only a candidate can be accepted"):
        accept_value(store, run_id, v.item_id, reviewer=R)
    with pytest.raises(ReviewError, match="not allowed while the run is values_in_review"):
        accept_finding(store, run_id, "anything", reviewer=R)
    accept_all_values(store, run_id)
    for item in review_queue(store, run_id):
        accept_finding(store, run_id, item.item_id, reviewer=R)
    finish_review(store, run_id)
    with pytest.raises(ReviewError, match="not allowed while the run is reviewed"):
        reject_value(store, run_id, v.item_id, reason="late change", reviewer=R)
