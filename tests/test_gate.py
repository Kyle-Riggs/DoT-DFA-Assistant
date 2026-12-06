"""Prompt contents (PR-05) and the schema & source gate (PR-06, PR-07)."""

import json
from datetime import date
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from dfa_assistant.gate import GateValue, MalformedResponse, gate, parse_response
from dfa_assistant.prompt import build_prompt, response_schema
from dfa_assistant.ruleset import load_rule_set

ROOT = Path(__file__).resolve().parents[1]
EVAL = date(2026, 6, 15)


@pytest.fixture(scope="module")
def rs():
    return load_rule_set(ROOT / "rulesets" / "v1.yaml")


def run_gate(rs, data, pages=1):
    return gate(data, rule_set=rs, page_count=pages, evaluation_date=EVAL)


# ---- what the model is offered (PR-05, NFR-11) ---------------------------------------------

def test_schema_offers_exactly_the_pinned_types_plus_unclassified(rs):
    schema = response_schema(rs)
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["document_type"]["enum"] == list(rs["document_types"]) + ["unclassified"]
    declared = {f for t in rs["document_types"].values() for f in t["date_fields"]}
    assert set(schema["properties"]["dates"]["items"]["properties"]["field"]["enum"]) == declared


def test_prompt_names_every_type_and_field_but_nothing_about_rules(rs):
    text = build_prompt(rs, 2)
    for name, spec in rs["document_types"].items():
        assert name in text and spec["label"] in text
        for f in spec["date_fields"]:
            assert f in text
    assert "2 page(s)" in text
    for forbidden in ("satisf", "severity", "disqualif", "391.", "RS-0", "evaluation date", "non_cdl", "driver class"):
        assert forbidden not in text.lower(), forbidden


# ---- parsing ----------------------------------------------------------------------------------

@pytest.mark.parametrize("raw", ["", "sure! here it is", "[1, 2]", '{"document_type": "application"}',
                                 '{"document_type": "x", "dates": "none"}'])
def test_unusable_answers_are_malformed(raw):
    with pytest.raises(MalformedResponse):
        parse_response(raw)


def test_fenced_json_is_accepted_unchanged():
    data = {"document_type": "application", "type_page": 1, "dates": []}
    assert parse_response("```json\n" + json.dumps(data) + "\n```") == data


# ---- admitting ----------------------------------------------------------------------------------

def test_well_formed_answer_is_admitted_as_candidates(rs):
    r = run_gate(rs, {"document_type": "motor_vehicle_record", "type_page": 1, "dates": [
        {"field": "inquiry_date", "value": "2026-02-10", "page": 1},
        {"field": "medical_certification_expiration_date", "value": "2027-02-01", "page": 1}]})
    assert r.issues == ()
    assert r.values == (GateValue("document_type", "motor_vehicle_record", 1),
                        GateValue("inquiry_date", "2026-02-10", 1),
                        GateValue("medical_certification_expiration_date", "2027-02-01", 1))


def test_unclassified_is_admitted_and_its_dates_ignored(rs):
    r = run_gate(rs, {"document_type": "unclassified", "type_page": 1,
                      "dates": [{"field": "expiration_date", "value": "2027-01-01", "page": 1}]})
    assert r.values == (GateValue("document_type", "unclassified", 1),)
    assert r.issues[0].reason == "schema_failure"


# ---- refusing (PR-06) ------------------------------------------------------------------------------

def test_type_that_was_not_offered_refuses_the_whole_answer(rs):
    r = run_gate(rs, {"document_type": "drivers_license", "type_page": 1,
                      "dates": [{"field": "expiration_date", "value": "2027-01-01", "page": 1}]})
    assert r.values == () and [i.reason for i in r.issues] == ["schema_failure"]


@pytest.mark.parametrize("type_page", [None, 0, 2, "1", True])
def test_type_without_a_valid_page_refuses_the_whole_answer(rs, type_page):
    r = run_gate(rs, {"document_type": "application", "type_page": type_page, "dates": []})
    assert r.values == () and r.issues[0].reason == "no_page_reference"


@pytest.mark.parametrize("item,reason,why", [
    ({"field": "review_date", "value": "2026-01-01", "page": 1}, "schema_failure", "not a declared date field"),
    ({"field": "date_of_birth", "value": "1980-01-01", "page": 1}, "schema_failure", "not a declared date field"),
    ({"field": "expiration_date", "value": "01/20/2027", "page": 1}, "schema_failure", "not written YYYY-MM-DD"),
    ({"field": "expiration_date", "value": "2027-02-30", "page": 1}, "schema_failure", "not a real calendar date"),
    ({"field": "expiration_date", "value": "2027-01-20"}, "no_page_reference", "without a valid page"),
    ({"field": "expiration_date", "value": "2027-01-20", "page": 3}, "no_page_reference", "without a valid page"),
    ("2027-01-20", "schema_failure", "not an object"),
])
def test_bad_date_entries_are_refused_and_never_repaired(rs, item, reason, why):
    r = run_gate(rs, {"document_type": "medical_examiner_certificate", "type_page": 1, "dates": [item]})
    assert r.values == (GateValue("document_type", "medical_examiner_certificate", 1),)  # the type still stands
    [issue] = r.issues
    assert issue.reason == reason and why in issue.detail


def test_a_field_given_twice_admits_neither(rs):
    r = run_gate(rs, {"document_type": "medical_examiner_certificate", "type_page": 1, "dates": [
        {"field": "expiration_date", "value": "2027-01-20", "page": 1},
        {"field": "expiration_date", "value": "2024-02-15", "page": 1}]})
    assert [v.field for v in r.values] == ["document_type"]
    assert len(r.issues) == 1 and "more than once" in r.issues[0].detail


def test_page_beyond_the_document_but_within_a_longer_one(rs):
    data = {"document_type": "application", "type_page": 2, "dates": []}
    assert run_gate(rs, data, pages=1).values == ()
    assert run_gate(rs, data, pages=2).values == (GateValue("document_type", "application", 2),)


# ---- implausible dates are admitted and flagged (PR-07) ------------------------------------------

@pytest.mark.parametrize("field,doc_type,value,flagged", [
    ("expiration_date", "medical_examiner_certificate", "2027-01-20", False),
    ("expiration_date", "medical_examiner_certificate", "1902-01-20", True),
    ("expiration_date", "medical_examiner_certificate", "2099-01-20", True),
    ("review_date", "annual_review_note", "2026-07-01", True),  # a review cannot be after the evaluation date
    ("review_date", "annual_review_note", "2026-06-15", False),
])
def test_implausible_dates_are_admitted_but_flagged(rs, field, doc_type, value, flagged):
    r = run_gate(rs, {"document_type": doc_type, "type_page": 1, "dates": [{"field": field, "value": value, "page": 1}]})
    v = r.values[1]
    assert v.value == value and bool(v.flags) == flagged and r.issues == ()
