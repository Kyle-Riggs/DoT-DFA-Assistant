"""Extraction Service on a run: gating, provenance, retries, halts, and end-to-end on every fixture."""

import json
from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.extraction import ExtractionHalted, extract_run
from dfa_assistant.intake import RunRequest, register
from dfa_assistant.model import ModelError, ModelInfo, ModelUnavailable
from dfa_assistant.preparation import pin_rule_set
from dfa_assistant.review import accept_value, review_queue
from dfa_assistant.states import HaltReason, RunState, TransitionError
from dfa_assistant.store import PageRecord, RunStore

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


def prepared(store, fx):
    """Register, then prepare without running OCR: illegible files are marked as OCR would mark them."""
    req = RunRequest(folder=ROOT / "fixtures" / fx["id"], driver_class=fx["driver_class"],
                     medical_variance=fx["medical_variance"], evaluation_date="2026-06-15",
                     rule_set_path=ROOT / "rulesets" / "v1.yaml")
    run_id = register(store, req, today=date(2026, 6, 15))
    pin_rule_set(store, run_id)
    docs = {d.filename: d for d in store.documents(run_id)}
    illegible = {docs[e["file"]].doc_id for e in fx["documents"] if e["read_state"] == "illegible"}
    pages = [PageRecord(d.doc_id, 1, 50, 50 if d.doc_id not in illegible else 0, 90.0, d.doc_id not in illegible)
             for d in docs.values() if d.read_state == "readable"]
    store.record_preparation(run_id, ocr_engine="test-stub", ocr_version="stub", settings={}, pages=pages,
                             unreadable={i: "no_usable_text" for i in illegible})
    return run_id


class TruthModel:
    """A fake model that answers with each document's ground truth from the manifest."""

    def __init__(self, store, run_id, fx, info=ModelInfo("fake-vl", "sha256:feed", "live", "test")):
        self._info, self.calls = info, []
        docs = {d.filename: d.sha256 for d in store.documents(run_id)}
        self.answers = {}
        for e in fx["documents"]:
            if e["read_state"] == "readable":
                self.answers[docs[e["file"]]] = json.dumps({
                    "document_type": e["type"], "type_page": 1,
                    "dates": [{"field": k, "value": v.isoformat(), "page": 1} for k, v in e["dates"].items()]})

    def info(self):
        return self._info

    def generate(self, key, prompt, images, schema):
        self.calls.append((key, len(images)))
        return self.answers[key]


class Scripted:
    """Answers from a list, one per call; an exception instance in the list is raised instead."""

    def __init__(self, script, info=ModelInfo("fake-vl", "sha256:feed", "live", "test")):
        self.script, self._info, self.calls = list(script), info, 0

    def info(self):
        if isinstance(self._info, Exception):
            raise self._info
        return self._info

    def generate(self, key, prompt, images, schema):
        self.calls += 1
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, Exception):
            raise item
        return item


def accept_all(store, run_id):
    for item in review_queue(store, run_id):
        if item.kind == "value":
            accept_value(store, run_id, item.item_id, reviewer="test")


# ---- normal path ----------------------------------------------------------------------------

def test_every_fixture_extracts_reviews_and_evaluates_to_ground_truth(store, manifest):
    for fx in manifest["fixtures"]:
        run_id = prepared(store, fx)
        model = TruthModel(store, run_id, fx)
        n = extract_run(store, run_id, model)
        assert store.current_state(run_id) is RunState.VALUES_IN_REVIEW
        readable = [e for e in fx["documents"] if e["read_state"] == "readable"]
        assert len(model.calls) == len(readable) and all(pages == 1 for _, pages in model.calls)
        assert n == sum(1 + len(e["dates"]) for e in readable)
        accept_all(store, run_id)  # the last accept evaluates automatically
        names = {d.doc_id: d.filename for d in store.documents(run_id)}
        got = {f.rule_id: f for f in store.findings(run_id) if f.rule_id}
        for rid, exp in fx["expected"].items():
            assert (got[rid].outcome, got[rid].severity) == (exp["outcome"], exp.get("severity")), (fx["id"], rid)
            assert names.get(got[rid].governing_doc) == exp.get("governing"), (fx["id"], rid)


def test_values_are_candidates_with_model_provenance(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = prepared(store, fx)
    extract_run(store, run_id, TruthModel(store, run_id, fx))
    vals = store.values(run_id)
    assert vals and all((v.status, v.origin, v.model_id) == ("candidate", "model", "fake-vl@sha256:feed") for v in vals)
    ext = store.extraction(run_id)
    assert (ext.model_id, ext.model_version, ext.mode, ext.prompt_version) == ("fake-vl", "sha256:feed", "live", "p1")


def test_unreadable_documents_are_not_sent_to_the_model(store, manifest):
    fx = fixture(manifest, "deg-unreadable-files")
    run_id = prepared(store, fx)
    model = TruthModel(store, run_id, fx)
    extract_run(store, run_id, model)
    unreadable = {d.sha256 for d in store.documents(run_id) if d.read_state != "readable"}
    assert not unreadable & {k for k, _ in model.calls}


# ---- the gate on real answers -------------------------------------------------------------------

def test_refused_parts_become_unresolved_entries_and_the_rest_is_kept(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = prepared(store, fx)
    answer = json.dumps({"document_type": "medical_examiner_certificate", "type_page": 1, "dates": [
        {"field": "expiration_date", "value": "01/20/2027", "page": 1},     # wrong format: refused
        {"field": "examination_date", "value": "2024-02-15", "page": 1}]})  # undeclared: refused
    extract_run(store, run_id, Scripted([answer]))
    assert all(v.field == "document_type" for v in store.values(run_id))
    reasons = {(u.reason, u.affected_item) for u in store.unresolved(run_id)}
    assert reasons == {("schema_failure", "expiration_date"), ("schema_failure", "examination_date")}
    accept_all(store, run_id)
    assert next(f for f in store.findings(run_id) if f.rule_id == "RS-06").outcome == "missing"  # never satisfied


# ---- retries (A2 7.7) ----------------------------------------------------------------------------

def test_one_retry_recovers_a_malformed_answer(store, manifest):
    fx = fixture(manifest, "sc03-mixed-deficiencies")  # 5 readable documents after OCR
    run_id = prepared(store, fx)
    good = json.dumps({"document_type": "application", "type_page": 1, "dates": []})
    model = Scripted(["not json at all", good])
    extract_run(store, run_id, model)
    assert model.calls == 6  # first document: bad + retry; four more: one each
    assert not [u for u in store.unresolved(run_id) if u.reason == "extraction_failed"]


def test_two_failures_record_extraction_failed_and_the_run_continues(store, manifest):
    fx = fixture(manifest, "sc03-mixed-deficiencies")
    run_id = prepared(store, fx)
    good = json.dumps({"document_type": "application", "type_page": 1, "dates": []})
    model = Scripted([ModelError("no answer within 180s"), "{broken", good])
    extract_run(store, run_id, model)
    [failed] = [u for u in store.unresolved(run_id) if u.reason == "extraction_failed"]
    assert "no answer within" in failed.detail and "not JSON" in failed.detail
    assert store.current_state(run_id) is RunState.VALUES_IN_REVIEW


# ---- halts (A2 7.7) -------------------------------------------------------------------------------

def test_model_unavailable_at_start_halts_in_prepared_and_resumes(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = prepared(store, fx)
    with pytest.raises(ExtractionHalted):
        extract_run(store, run_id, Scripted(["{}"], info=ModelUnavailable("cannot reach the model runtime")))
    last = store.state_history(run_id)[-1]
    assert (last.state, last.halt_reason) == (RunState.HALTED, HaltReason.MODEL_UNAVAILABLE)
    assert store.resume(run_id) is RunState.PREPARED
    extract_run(store, run_id, TruthModel(store, run_id, fx))
    assert store.current_state(run_id) is RunState.VALUES_IN_REVIEW


def test_model_lost_part_way_stores_nothing(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = prepared(store, fx)
    good = json.dumps({"document_type": "application", "type_page": 1, "dates": []})
    with pytest.raises(ExtractionHalted):
        extract_run(store, run_id, Scripted([good, good, ModelUnavailable("connection refused")]))
    assert store.values(run_id) == [] and store.unresolved(run_id) == [] and store.extraction(run_id) is None


def test_extraction_requires_a_prepared_run(store, manifest):
    fx = fixture(manifest, "sc01-control")
    run_id = register(store, RunRequest(folder=ROOT / "fixtures" / fx["id"], driver_class="non_cdl",
                                        medical_variance=False, evaluation_date="2026-06-15",
                                        rule_set_path=ROOT / "rulesets" / "v1.yaml"), today=date(2026, 6, 15))
    with pytest.raises(TransitionError, match="only a prepared run"):
        extract_run(store, run_id, Scripted(["{}"]))


def test_nothing_to_review_evaluates_at_once(store, tmp_path):
    folder = tmp_path / "drv"
    folder.mkdir()
    (folder / "empty.png").write_bytes(b"")
    run_id = register(store, RunRequest(folder=folder, driver_class="non_cdl", medical_variance=False,
                                        evaluation_date="2026-06-15", rule_set_path=ROOT / "rulesets" / "v1.yaml"),
                      today=date(2026, 6, 15))
    pin_rule_set(store, run_id)
    store.record_preparation(run_id, ocr_engine="test-stub", ocr_version="stub", settings={}, pages=[], unreadable={})
    assert extract_run(store, run_id, Scripted(["{}"])) == 0
    assert store.current_state(run_id) is RunState.FINDINGS_IN_REVIEW
    assert all(f.outcome in ("missing", "unreadable") for f in store.findings(run_id))
