import sqlite3
from itertools import count

import pytest

from dfa_assistant.states import HaltReason, RunState, TransitionError
from dfa_assistant.store import DocumentRecord, RunStore, StoreError

S = RunState


@pytest.fixture
def store(tmp_path):
    ticks = count()
    ids = count(1)
    s = RunStore(tmp_path / "carrier.sqlite",
                 clock=lambda: f"2026-06-15T00:00:{next(ticks):02d}+00:00",
                 new_id=lambda: f"run-{next(ids)}")
    yield s
    s.close()


def new_run(store, **over):
    args = dict(driver_ref="drv-001", driver_class="cdl", medical_variance=False,
                evaluation_date="2026-06-15", folder_path="fixtures/drv-001",
                rule_set_path="rulesets/v1.yaml")
    args.update(over)
    return store.create_run(**args)


def test_run_record_round_trips_and_has_no_state_until_registered(store):
    run_id = new_run(store, medical_variance=True, model_id="m", model_version="1", prompt_version="p1")
    rec = store.get_run(run_id)
    assert (rec.run_id, rec.driver_class, rec.medical_variance, rec.model_id) == ("run-1", "cdl", True, "m")
    assert store.current_state(run_id) is None


def test_full_lifecycle_is_logged_in_order(store):
    run_id = new_run(store)
    for target in (S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW, S.FINDINGS_IN_REVIEW, S.REVIEWED, S.EXPORTED):
        store.advance(run_id, target)
    assert [e.state for e in store.state_history(run_id)] == [
        S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW, S.FINDINGS_IN_REVIEW, S.REVIEWED, S.EXPORTED]
    assert store.current_state(run_id) is S.EXPORTED


def test_illegal_move_is_refused_and_not_logged(store):
    run_id = new_run(store)
    store.advance(run_id, S.REGISTERED)
    with pytest.raises(TransitionError):
        store.advance(run_id, S.EXPORTED)
    assert store.current_state(run_id) is S.REGISTERED
    assert len(store.state_history(run_id)) == 1


def test_correction_starts_a_new_round(store):
    run_id = new_run(store)
    for target in (S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW):
        store.advance(run_id, target)
    assert store.current_round(run_id) == 0
    store.advance(run_id, S.FINDINGS_IN_REVIEW)
    assert store.current_round(run_id) == 1
    store.advance(run_id, S.VALUES_IN_REVIEW, detail="value corrected")
    store.advance(run_id, S.FINDINGS_IN_REVIEW)
    assert store.current_round(run_id) == 2


def test_model_unavailable_halts_and_resumes_in_prepared(store):
    run_id = new_run(store)
    store.advance(run_id, S.REGISTERED)
    store.advance(run_id, S.PREPARED)
    store.halt(run_id, HaltReason.MODEL_UNAVAILABLE, "runtime not reachable")
    assert store.current_state(run_id) is S.HALTED
    assert store.state_history(run_id)[-1].halt_reason is HaltReason.MODEL_UNAVAILABLE
    assert store.resume(run_id) is S.PREPARED
    store.advance(run_id, S.VALUES_IN_REVIEW)  # carries on from where it stopped


def test_checksum_change_voids_the_run(store):
    run_id = new_run(store)
    for target in (S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW, S.FINDINGS_IN_REVIEW, S.REVIEWED):
        store.advance(run_id, target)
    store.halt(run_id, HaltReason.CHECKSUM_CHANGED, "drv-001/mvr.png")
    with pytest.raises(TransitionError, match="voided"):
        store.resume(run_id)
    with pytest.raises(TransitionError):
        store.advance(run_id, S.EXPORTED)


def test_resume_requires_a_halted_run(store):
    run_id = new_run(store)
    store.advance(run_id, S.REGISTERED)
    with pytest.raises(TransitionError, match="only a halted run"):
        store.resume(run_id)


def test_unknown_run_is_an_error(store):
    with pytest.raises(StoreError, match="no run"):
        store.current_state("nope")


def test_driver_class_is_constrained(store):
    with pytest.raises(sqlite3.IntegrityError):
        new_run(store, driver_class="truck")


def test_state_survives_reopening_the_file(tmp_path):
    path = tmp_path / "carrier.sqlite"
    with RunStore(path) as s:
        run_id = new_run(s)
        s.advance(run_id, S.REGISTERED)
    with RunStore(path) as s:
        assert s.current_state(run_id) is S.REGISTERED


@pytest.mark.parametrize("sql", [
    "DELETE FROM runs",
    "DELETE FROM run_state_log",
    "UPDATE runs SET driver_class = 'non_cdl'",
    "UPDATE run_state_log SET state = 'exported'",
])
def test_runs_and_state_log_are_append_only(store, sql):
    run_id = new_run(store)
    store.advance(run_id, S.REGISTERED)
    with pytest.raises(sqlite3.IntegrityError, match="append-only|immutable"):
        with store.conn:
            store.conn.execute(sql)


def _seed_value_and_finding(store):
    run_id = new_run(store)
    c = store.conn
    with c:
        c.execute("INSERT INTO documents VALUES ('d1', ?, 'mvr.png', 'png', 10, 'abc', 'readable', NULL, 1, 't')", (run_id,))
        c.execute("INSERT INTO candidate_values VALUES ('v1', ?, 'd1', 1, 'inquiry_date', '2026-01-02', 'model', 'm', 'candidate', NULL, 0, NULL)", (run_id,))
        c.execute("INSERT INTO findings (finding_id, run_id, round, rule_id, doc_id, citation, outcome, severity, statement, action_required, anchors, status) "
                  "VALUES ('f1', ?, 1, 'RS-02', NULL, '49 CFR 391.51(b)(2)', 'satisfied', 'recordkeeping', 's', 'a', '[]', 'candidate')", (run_id,))
    return run_id


def test_value_status_may_change_but_value_may_not(store):
    _seed_value_and_finding(store)
    with store.conn:
        store.conn.execute("UPDATE candidate_values SET status = 'accepted' WHERE value_id = 'v1'")
    with pytest.raises(sqlite3.IntegrityError, match="only status"):
        with store.conn:
            store.conn.execute("UPDATE candidate_values SET value = '2026-01-03' WHERE value_id = 'v1'")


def test_finding_outcome_and_citation_cannot_be_corrected_directly(store):
    _seed_value_and_finding(store)
    with store.conn:
        store.conn.execute("UPDATE findings SET status = 'corrected', severity = 'disqualifying' WHERE finding_id = 'f1'")
    for sql in ("UPDATE findings SET outcome = 'missing'", "UPDATE findings SET citation = 'x'"):
        with pytest.raises(sqlite3.IntegrityError, match="only status, severity"):
            with store.conn:
                store.conn.execute(sql)


def test_correct_and_reject_actions_require_a_reason(store):
    run_id = _seed_value_and_finding(store)
    insert = "INSERT INTO review_actions (run_id, item_kind, item_id, action, reason, reviewer, at) VALUES (?, 'value', 'v1', ?, ?, 'kr', 't')"
    with store.conn:
        store.conn.execute(insert, (run_id, "accept", None))
    for action, reason in (("correct", None), ("reject", "  ")):
        with pytest.raises(sqlite3.IntegrityError):
            with store.conn:
                store.conn.execute(insert, (run_id, action, reason))


def test_rule_set_is_pinned_once(store):
    run_id = new_run(store)
    assert store.rule_set_pin(run_id) is None
    store.pin_rule_set(run_id, rule_set_id="cfr49", rule_set_version="1", rule_set_sha256="ab" * 32)
    pin = store.rule_set_pin(run_id)
    assert (pin.rule_set_id, pin.rule_set_version) == ("cfr49", "1")
    with pytest.raises(StoreError, match="already has a pinned rule set"):
        store.pin_rule_set(run_id, rule_set_id="cfr49", rule_set_version="2", rule_set_sha256="cd" * 32)


def _doc(doc_id, filename, read_state="readable", reason=None):
    return DocumentRecord(doc_id, filename, "png", 10, "00" * 32, read_state, reason, 1 if read_state == "readable" else None)


def test_documents_round_trip_in_id_order(store):
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d02", "b.png", "unreadable", "zero_byte"), _doc("d01", "a.png")])
    assert [d.doc_id for d in store.documents(run_id)] == ["d01", "d02"]
    assert store.documents(run_id)[1].read_reason == "zero_byte"


def test_document_batch_is_all_or_nothing(store):
    run_id = new_run(store)
    with pytest.raises(sqlite3.IntegrityError):
        store.add_documents(run_id, [_doc("d01", "a.png"), _doc("d02", "a.png")])  # duplicate filename
    assert store.documents(run_id) == []


def test_document_can_only_be_downgraded_to_unreadable(store):
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d01", "a.png"), _doc("d02", "b.png", "unreadable", "corrupt")])
    store.mark_unreadable("d01", "no_usable_text")
    assert store.documents(run_id)[0].read_state == "unreadable"
    with pytest.raises(sqlite3.IntegrityError, match="only a readable -> unreadable"):
        with store.conn:
            store.conn.execute("UPDATE documents SET read_state = 'readable', read_reason = NULL WHERE doc_id = 'd02'")
    with pytest.raises(sqlite3.IntegrityError, match="only a readable -> unreadable"):
        with store.conn:
            store.conn.execute("UPDATE documents SET sha256 = 'x' WHERE doc_id = 'd02'")
    with pytest.raises(StoreError, match="no document"):
        store.mark_unreadable("nope", "no_usable_text")


def test_values_round_trip(store):
    from dfa_assistant.store import ValueRecord
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d01", "a.png")])
    v = ValueRecord("v1", "d01", 1, "document_type", "application", "model", "m", "candidate", None, 0)
    store.add_values(run_id, [v])
    assert store.values(run_id) == [v]


def test_record_evaluation_is_atomic_and_rounds_are_kept(store):
    from dfa_assistant.store import FindingRecord
    run_id = new_run(store)
    for target in (S.REGISTERED, S.PREPARED, S.VALUES_IN_REVIEW):
        store.advance(run_id, target)
    f1 = FindingRecord("f-r1", 1, "RS-01", None, "§ 391.51(b)(1)", "missing", "recordkeeping", "s", "a")
    assert store.record_evaluation(run_id, [f1], ["d9"]) == 1
    assert store.current_state(run_id) is S.FINDINGS_IN_REVIEW
    assert store.findings(run_id) == [f1] and store.unmatched(run_id) == ["d9"]
    # a duplicate finding id aborts the whole round: no state change, no round row
    store.advance(run_id, S.VALUES_IN_REVIEW)
    dup = FindingRecord("f-r1", 2, "RS-01", None, "§ 391.51(b)(1)", "missing", "recordkeeping", "s", "a")
    with pytest.raises(sqlite3.IntegrityError):
        store.record_evaluation(run_id, [dup], [])
    assert store.current_state(run_id) is S.VALUES_IN_REVIEW and store.current_round(run_id) == 1
    f2 = FindingRecord("f-r2", 2, "RS-01", None, "§ 391.51(b)(1)", "satisfied", None, "s", None)
    store.record_evaluation(run_id, [f2], [])
    assert store.findings(run_id) == [f2] and store.findings(run_id, round=1) == [f1]


def test_record_evaluation_refused_outside_value_review(store):
    run_id = new_run(store)
    store.advance(run_id, S.REGISTERED)
    with pytest.raises(TransitionError):
        store.record_evaluation(run_id, [], [])


def test_links_round_trip_and_one_link_per_document(store):
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d01", "a.png", "unreadable", "corrupt")])
    store.add_link(run_id, rule_id="RS-03", doc_id="d01", reviewer="kr", reason="looks like the road test")
    assert [(l.rule_id, l.doc_id) for l in store.links(run_id)] == [("RS-03", "d01")]
    with pytest.raises(sqlite3.IntegrityError):
        store.add_link(run_id, rule_id="RS-01", doc_id="d01", reviewer="kr")


def test_unresolved_entries_round_trip(store):
    from dfa_assistant.store import UnresolvedEntry
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d01", "a.png")])
    e = UnresolvedEntry("u1", "d01", "extraction_failed", None, "model timed out twice")
    store.add_unresolved(run_id, [e])
    assert store.unresolved(run_id) == [e]
    with pytest.raises(sqlite3.IntegrityError):
        store.add_unresolved(run_id, [UnresolvedEntry("u2", "d01", "made_up_reason")])


def test_review_action_counts(store):
    run_id = new_run(store)
    insert = "INSERT INTO review_actions (run_id, item_kind, item_id, action, reason, reviewer, at) VALUES (?,?,?,?,?,'kr','t')"
    with store.conn:
        store.conn.execute(insert, (run_id, "value", "v1", "accept", None))
        store.conn.execute(insert, (run_id, "value", "v2", "reject", "illegible date"))
        store.conn.execute(insert, (run_id, "finding", "f1", "accept", None))
    assert store.review_action_counts(run_id) == {
        "value": {"accept": 1, "correct": 0, "reject": 1}, "finding": {"accept": 1, "correct": 0, "reject": 0}}


def test_commit_review_is_all_or_nothing(store):
    from dfa_assistant.store import ReviewAction, ReviewChange, ValueRecord
    run_id = _seed_value_and_finding(store)
    good = ReviewChange(action=ReviewAction("value", "v1", "accept", "2026-01-02", "2026-01-02", None, "kr"),
                        value_status=("v1", "accepted"))
    store.commit_review(run_id, good)
    assert store.values(run_id)[0].status == "accepted" and len(store.review_log(run_id)) == 1
    # the correction row collides with an existing id, so the action row and status change roll back too
    bad = ReviewChange(action=ReviewAction("value", "v1", "correct", "2026-01-02", "2026-01-03", "typo", "kr"),
                       value_status=("v1", "corrected"),
                       new_value=ValueRecord("v1", "d1", 1, "inquiry_date", "2026-01-03", "reviewer", None, "accepted", None, 0, "v1"))
    with pytest.raises(sqlite3.IntegrityError):
        store.commit_review(run_id, bad)
    assert store.values(run_id)[0].status == "accepted" and len(store.review_log(run_id)) == 1


def test_commit_review_refuses_unknown_items(store):
    from dfa_assistant.store import ReviewChange
    run_id = _seed_value_and_finding(store)
    with pytest.raises(StoreError, match="no value"):
        store.commit_review(run_id, ReviewChange(value_status=("nope", "accepted")))
    with pytest.raises(StoreError, match="no finding"):
        store.commit_review(run_id, ReviewChange(finding_update=("nope", "accepted", None, None)))


def test_record_preparation_is_atomic_and_needs_a_pin(store):
    from dfa_assistant.store import PageRecord
    run_id = new_run(store)
    store.add_documents(run_id, [_doc("d01", "a.png"), _doc("d02", "b.png")])
    store.advance(run_id, S.REGISTERED)
    pages = [PageRecord("d01", 1, 40, 38, 91.5, True), PageRecord("d02", 1, 0, 0, None, False)]
    with pytest.raises(StoreError, match="pinned rule set"):
        store.record_preparation(run_id, ocr_engine="tesseract", ocr_version="5", settings={}, pages=pages,
                                 unreadable={"d02": "no_usable_text"})
    store.pin_rule_set(run_id, rule_set_id="r", rule_set_version="1", rule_set_sha256="0" * 64)
    # a duplicate page aborts everything: no preparation row, no downgrade, no state change
    with pytest.raises(sqlite3.IntegrityError):
        store.record_preparation(run_id, ocr_engine="tesseract", ocr_version="5", settings={},
                                 pages=pages + [pages[0]], unreadable={"d02": "no_usable_text"})
    assert store.preparation(run_id) is None and store.documents(run_id)[1].read_state == "readable"
    assert store.current_state(run_id) is S.REGISTERED
    store.record_preparation(run_id, ocr_engine="tesseract", ocr_version="5.3.4", settings={"min_words": 5},
                             pages=pages, unreadable={"d02": "no_usable_text"})
    assert store.current_state(run_id) is S.PREPARED
    assert store.preparation(run_id).settings == {"min_words": 5}
    assert store.pages(run_id) == pages
    assert (store.documents(run_id)[1].read_state, store.documents(run_id)[1].read_reason) == ("unreadable", "no_usable_text")
