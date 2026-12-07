"""Rule Evaluation against ground truth (fixtures/manifest.yaml) and hand-built edge cases."""

from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.evaluation import (
    DatedValue,
    EvalDocument,
    Link,
    add_months,
    evaluate,
)
from dfa_assistant.ruleset import load_rule_set

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rs():
    return load_rule_set(ROOT / "rulesets" / "v1.yaml")


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def truth_documents(fx):
    """Ground truth loaded as if every value were accepted (A2 build step 3)."""
    docs = []
    for d in fx["documents"]:
        readable = d["read_state"] == "readable"
        docs.append(EvalDocument(
            doc_id=f"doc:{d['file']}",
            filename=d["file"],
            readable=readable,
            read_reason=None if readable else d["read_state"],
            doc_type=d["type"] if readable else None,
            type_page=1 if readable else None,
            dates={k: DatedValue(v, 1) for k, v in d["dates"].items()} if readable else {},
        ))
    return docs


def run(fx, rs, links=()):
    return evaluate(rs, driver_class=fx["driver_class"], medical_variance=fx["medical_variance"],
                    evaluation_date=date(2026, 6, 15), documents=truth_documents(fx), links=list(links))


def name(doc_id):
    return doc_id.removeprefix("doc:")


def check_expected(fx, ev, expected):
    assert [f.rule_id for f in ev.findings if f.rule_id] == sorted(expected), fx["id"]
    for rid, exp in expected.items():
        f = ev.for_rule(rid)
        where = f"{fx['id']} {rid}"
        assert f.outcome == exp["outcome"], where
        assert f.severity == exp.get("severity"), where
        assert (name(f.governing) if f.governing else None) == exp.get("governing"), where
        assert sorted(map(name, f.superseded)) == sorted(exp.get("superseded", [])), where


# ---- ground truth (E-01) ---------------------------------------------------------

def test_every_fixture_matches_its_expected_outcomes(manifest, rs):
    for fx in manifest["fixtures"]:
        check_expected(fx, run(fx, rs), fx["expected"])


def test_escalation_set_matches_ground_truth(manifest, rs):
    for fx in manifest["fixtures"]:
        assert sorted(f.rule_id for f in run(fx, rs).escalation) == sorted(fx["escalation"]), fx["id"]


def test_each_unreadable_file_yields_exactly_one_unreadable_finding(manifest, rs):
    for fx in manifest["fixtures"]:
        ev = run(fx, rs)
        unreadable = sorted(name(f.doc_id) for f in ev.findings if f.outcome == "unreadable")
        assert unreadable == sorted(fx.get("unreadable_findings", [])), fx["id"]
        for f in ev.findings:
            if f.outcome == "unreadable":
                assert (f.severity, f.citation, f.rule_id) == ("recordkeeping", "§ 391.51(b)", None)


def test_unmatched_documents_match_ground_truth(manifest, rs):
    for fx in manifest["fixtures"]:
        assert sorted(map(name, run(fx, rs).unmatched)) == sorted(fx.get("unmatched", [])), fx["id"]


def test_reviewer_link_makes_the_item_unresolved_never_satisfied(manifest, rs):
    for fx in (f for f in manifest["fixtures"] if "after_reviewer_link" in f):
        for rid, exp in fx["after_reviewer_link"].items():
            ev = run(fx, rs, [Link(rid, f"doc:{exp['linked']}")])
            f = ev.for_rule(rid)
            assert (f.outcome, f.severity) == (exp["outcome"], exp["severity"])
            assert [name(d) for d in f.linked] == [exp["linked"]]
            # The unreadable finding now cites the linked item's subsection (PR-13).
            u = next(x for x in ev.findings if x.doc_id == f"doc:{exp['linked']}")
            assert u.citation == next(r["citation"] for r in rs["rules"] if r["rule_id"] == rid)
            assert f"The reviewer linked it to {rid} (" in u.statement


# ---- determinism (E-03) ------------------------------------------------------------

def test_twenty_repeat_runs_are_identical(manifest, rs):
    for fx in manifest["fixtures"]:
        first = run(fx, rs)
        assert all(run(fx, rs) == first for _ in range(19)), fx["id"]


def test_document_order_does_not_change_the_result(manifest, rs):
    for fx in manifest["fixtures"]:
        docs = truth_documents(fx)
        kw = dict(driver_class=fx["driver_class"], medical_variance=fx["medical_variance"],
                  evaluation_date=date(2026, 6, 15))
        assert evaluate(rs, documents=docs, **kw) == evaluate(rs, documents=docs[::-1], **kw), fx["id"]


# ---- every finding is traceable (NFR-04) and templated (PR-13, PR-14) ----------------

def test_findings_carry_rule_citation_and_source_anchors(manifest, rs):
    citations = {r["rule_id"]: r["citation"] for r in rs["rules"]}
    for fx in manifest["fixtures"]:
        for f in run(fx, rs).findings:
            assert f.statement.endswith(f"[49 CFR {f.citation}]")
            if f.rule_id:
                assert f.citation == citations[f.rule_id]
            if f.outcome in ("satisfied", "out_of_date"):
                assert f.anchors and all(a.doc_id == f.governing and a.page == 1 for a in f.anchors)
            if f.outcome != "satisfied":
                assert f.action
            else:
                assert f.action is None and f.severity is None


def test_statements_for_the_mixed_deficiency_folder(manifest, rs):
    fx = next(f for f in manifest["fixtures"] if f["id"] == "sc03-mixed-deficiencies")
    ev = run(fx, rs)
    assert ev.for_rule("RS-01").statement == (
        "Application for employment: not found in the driver qualification file. "
        "Action: Obtain the application for employment and place it in the file. [49 CFR § 391.51(b)(1)]")
    assert ev.for_rule("RS-05").statement == (
        "Note of the annual review of the driving record: dated 2025-04-10, more than 12 months before "
        "2026-06-15 (annual-review.png). Action: Replace with a current note of the annual review of the "
        "driving record. [49 CFR § 391.51(b)(5)]")


def test_disqualifying_action_says_do_not_dispatch(manifest, rs):
    fx = next(f for f in manifest["fixtures"] if f["id"] == "sc02a-noncdl-medical-expired")
    f = run(fx, rs).for_rule("RS-06")
    assert "expired 2026-02-15" in f.statement
    assert f.action.startswith("Do not dispatch the driver until a current medical examiner's certificate")


# ---- edge cases not in the manifest -------------------------------------------------

def _doc(doc_id, doc_type, dates=None, rejected=(), readable=True):
    return EvalDocument(doc_id, f"{doc_id}.png", readable, None if readable else "corrupt",
                        doc_type if readable else None, 1 if readable else None,
                        {k: DatedValue(v, 1) for k, v in (dates or {}).items()}, frozenset(rejected))


def _eval(rs, docs, links=(), driver_class="non_cdl"):
    return evaluate(rs, driver_class=driver_class, medical_variance=False,
                    evaluation_date=date(2026, 6, 15), documents=docs, links=list(links))


def test_rejected_required_date_makes_the_item_unresolved_not_missing(rs):
    ev = _eval(rs, [_doc("med", "medical_examiner_certificate", rejected={"expiration_date"})])
    f = ev.for_rule("RS-06")
    assert (f.outcome, f.severity) == ("unresolved", "disqualifying")
    assert f.escalates and "Do not dispatch" in f.action


def test_a_validated_current_document_still_satisfies_beside_a_rejected_one(rs):
    ev = _eval(rs, [_doc("a", "medical_examiner_certificate", {"expiration_date": date(2027, 1, 1)}),
                    _doc("b", "medical_examiner_certificate", rejected={"expiration_date"})])
    assert ev.for_rule("RS-06").outcome == "satisfied"


def test_document_with_rejected_type_is_unmatched_and_satisfies_nothing(rs):
    ev = _eval(rs, [_doc("x", None)])
    assert ev.unmatched == ("x",)
    assert ev.for_rule("RS-01").outcome == "missing"


def test_unclassified_document_is_unmatched(rs):
    assert _eval(rs, [_doc("x", "unclassified")]).unmatched == ("x",)


def test_ties_on_the_selection_date_break_by_filename(rs):
    same = {"inquiry_date": date(2026, 2, 1)}
    ev = _eval(rs, [_doc("mvr-b", "motor_vehicle_record", same), _doc("mvr-a", "motor_vehicle_record", same)])
    assert ev.for_rule("RS-04").governing == "mvr-a" and ev.for_rule("RS-04").superseded == ("mvr-b",)


def test_link_must_name_an_unreadable_document_and_an_applicable_rule(rs):
    docs = [_doc("ok", "application"), _doc("bad", None, readable=False)]
    with pytest.raises(ValueError, match="unreadable document"):
        _eval(rs, docs, [Link("RS-01", "ok")])
    with pytest.raises(ValueError, match="does not apply"):
        _eval(rs, docs, [Link("RS-07", "bad")])  # RS-07 is CDL-only; run is non-CDL


def test_link_does_not_override_a_satisfied_item(rs):
    docs = [_doc("app", "application"), _doc("blur", None, readable=False)]
    f = _eval(rs, docs, [Link("RS-01", "blur")]).for_rule("RS-01")
    assert f.outcome == "satisfied" and f.linked == ("blur",)


@pytest.mark.parametrize("start,months,expected", [
    (date(2025, 6, 15), 12, date(2026, 6, 15)),
    (date(2024, 2, 29), 12, date(2025, 2, 28)),
    (date(2025, 1, 31), 1, date(2025, 2, 28)),
    (date(2025, 11, 30), 3, date(2026, 2, 28)),
])
def test_add_months_clamps_to_month_end(start, months, expected):
    assert add_months(start, months) == expected


# ---- requirement audit (FR-05, NFR-11) -----------------------------------------------

def test_removing_a_rule_from_the_rule_set_removes_only_its_finding(manifest, rs, tmp_path):
    """FR-05: the rules live in the rule set, not in code. Dropping one entry from an
    edited copy changes the findings by exactly that entry, with no code change."""
    for removed in [r["rule_id"] for r in rs["rules"]]:
        data = yaml.safe_load((ROOT / "rulesets" / "v1.yaml").read_text(encoding="utf-8"))
        data["version"] = f"1-without-{removed}"
        data["rules"] = [r for r in data["rules"] if r["rule_id"] != removed]
        path = tmp_path / f"without-{removed}.yaml"
        path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
        edited = load_rule_set(path)
        for fx in manifest["fixtures"]:
            before = [f for f in run(fx, rs).findings if f.rule_id != removed]
            assert list(run(fx, edited).findings) == before, (removed, fx["id"])


def test_no_model_code_is_reachable_from_rule_evaluation_or_review():
    """NFR-11 / NFR-16: only the extraction step (and the command line that wires it)
    imports the model client; evaluation, review, the report, and the store never do."""
    import ast

    src = ROOT / "src" / "dfa_assistant"
    allowed = {"model.py", "extraction.py", "cli.py"}
    for py in sorted(src.glob("*.py")):
        if py.name in allowed:
            continue
        for node in ast.walk(ast.parse(py.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom):
                mod = (node.module or "").split(".")[-1]
                assert mod not in {"model", "extraction"}, py.name
            elif isinstance(node, ast.Import):
                assert not any(a.name.endswith((".model", ".extraction")) for a in node.names), py.name
