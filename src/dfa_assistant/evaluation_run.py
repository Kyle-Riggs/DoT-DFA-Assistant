"""Run one evaluation round from the store (A2 I-10, PR-08, PR-15, PR-18).

Reads the run's documents, validated values, and reviewer links; evaluates them
with the pure engine against the pinned rule set; and records the round's
findings and the move to *Findings in review* in one transaction.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import date

from .evaluation import DatedValue, EvalDocument, Link, evaluate
from .preparation import load_pinned_rule_set
from .store import FindingRecord, RunStore

DOCUMENT_TYPE = "document_type"


class EvaluationBlocked(RuntimeError):
    """Evaluation cannot start: some value is still a candidate (PR-08)."""

    def __init__(self, open_values: list[str]):
        self.open_values = open_values
        super().__init__(f"{len(open_values)} value(s) still awaiting review: {', '.join(open_values)}")


def build_eval_documents(store: RunStore, run_id: str) -> list[EvalDocument]:
    """Turn stored documents and values into engine input. Only accepted values count (PR-08)."""
    values = store.values(run_id)
    open_values = [v.value_id for v in values if v.status == "candidate"]
    if open_values:
        raise EvaluationBlocked(open_values)

    accepted: dict[tuple[str, str], object] = {}
    rejected: set[tuple[str, str]] = set()
    for v in values:
        key = (v.doc_id, v.field)
        if v.status == "accepted":
            if key in accepted:
                raise ValueError(f"two accepted values for {v.doc_id} {v.field}")
            accepted[key] = v
        elif v.status == "rejected":
            rejected.add(key)

    docs = []
    for d in store.documents(run_id):
        if d.read_state != "readable":  # PR-09: an unreadable document satisfies nothing
            docs.append(EvalDocument(d.doc_id, d.filename, False, d.read_reason))
            continue
        type_value = accepted.get((d.doc_id, DOCUMENT_TYPE))
        dates = {f: DatedValue(date.fromisoformat(v.value), v.page)
                 for (doc_id, f), v in accepted.items() if doc_id == d.doc_id and f != DOCUMENT_TYPE}
        rejected_fields = frozenset(f for (doc_id, f) in rejected
                                    if doc_id == d.doc_id and f != DOCUMENT_TYPE and f not in dates)
        docs.append(EvalDocument(
            d.doc_id, d.filename, True, None,
            type_value.value if type_value else None,
            type_value.page if type_value else None,
            dates, rejected_fields))
    return docs


def evaluate_run(store: RunStore, run_id: str) -> int:
    """Evaluate the run's validated values; return the new round number."""
    run = store.get_run(run_id)
    rule_set = load_pinned_rule_set(store, run_id)
    documents = build_eval_documents(store, run_id)
    links = [Link(l.rule_id, l.doc_id) for l in store.links(run_id)]
    result = evaluate(rule_set, driver_class=run.driver_class, medical_variance=run.medical_variance,
                      evaluation_date=date.fromisoformat(run.evaluation_date), documents=documents, links=links)
    rnd = store.current_round(run_id) + 1
    records = [
        FindingRecord(
            finding_id=f"{run_id}-r{rnd}-{f.rule_id}" if f.rule_id else f"{f.doc_id}-r{rnd}-unreadable",
            round=rnd, rule_id=f.rule_id, doc_id=f.doc_id, citation=f.citation, outcome=f.outcome,
            severity=f.severity, statement=f.statement, action_required=f.action,
            anchors=[asdict(a) for a in f.anchors], governing_doc=f.governing,
            superseded=list(f.superseded), linked=list(f.linked))
        for f in result.findings
    ]
    return store.record_evaluation(run_id, records, list(result.unmatched))
