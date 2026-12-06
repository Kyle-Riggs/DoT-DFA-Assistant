"""Review service: the rules behind the Review Workbench (A2 7.2, 7.6; FR-13, FR-14; PR-16 to PR-18).

Every status change on a value or finding goes through this module, and each
one commits atomically with its review-log entry (I-11, NFR-06).

  * Values are reviewed first, then findings, disqualifying findings first (PR-16).
  * Correct and reject require a reason (PR-17). A finding's outcome and citation
    cannot be corrected; the reviewer corrects the underlying value instead.
  * When no value is left a candidate, evaluation runs automatically (A2 7.6).
  * Correcting or rejecting a value, or linking an unreadable file, after
    evaluation returns the run to value review and re-evaluates it as a new
    round; earlier rounds stay in the store (PR-18).
  * The reviewer ends the review explicitly with ``finish_review``, which is
    refused while any live finding is a candidate (CP4).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date

from .evaluation import UNCLASSIFIED, rule_applies
from .evaluation_run import DOCUMENT_TYPE, evaluate_run
from .preparation import load_pinned_rule_set
from .states import RunState
from .store import FindingRecord, ReviewAction, ReviewChange, RunStore, UnresolvedEntry, ValueRecord

SEVERITIES = ("recordkeeping", "disqualifying")
_FINDING_ORDER = {"disqualifying": 0, "recordkeeping": 1, None: 2}


class ReviewError(ValueError):
    """The action is not allowed; nothing was changed."""


@dataclass(frozen=True)
class QueueItem:
    kind: str  # value | finding
    item_id: str
    doc_id: str | None
    page: int | None
    label: str  # what the reviewer is asked to confirm
    current: str  # the value or statement
    status: str


# ---- helpers ------------------------------------------------------------------------

def _need(text: str | None, what: str) -> str:
    if text is None or not str(text).strip():
        raise ReviewError(f"{what} is required")
    return str(text).strip()


def _state(store: RunStore, run_id: str, *allowed: RunState) -> RunState:
    state = store.current_state(run_id)
    if state not in allowed:
        raise ReviewError(f"not allowed while the run is {state.value if state else 'unregistered'}")
    return state


def _value(store: RunStore, run_id: str, value_id: str) -> ValueRecord:
    v = next((v for v in store.values(run_id) if v.value_id == value_id), None)
    if v is None:
        raise ReviewError(f"no value {value_id} in this run")
    return v


def _live_finding(store: RunStore, run_id: str, finding_id: str) -> FindingRecord:
    f = next((f for f in store.findings(run_id) if f.finding_id == finding_id), None)
    if f is None:
        raise ReviewError(f"no live finding {finding_id} in this run")
    return f


def _after_change(store: RunStore, run_id: str) -> None:
    """Evaluate automatically once no value is a candidate (A2 7.6, CP3)."""
    if store.current_state(run_id) is RunState.VALUES_IN_REVIEW and not any(
            v.status == "candidate" for v in store.values(run_id)):
        evaluate_run(store, run_id)


def _check_new_value(store: RunStore, run_id: str, v: ValueRecord, new_value: str) -> str:
    """A corrected value must itself be well formed, as the gate would require (PR-06)."""
    types = load_pinned_rule_set(store, run_id)["document_types"]
    if v.field == DOCUMENT_TYPE:
        if new_value not in types and new_value != UNCLASSIFIED:
            raise ReviewError(f"'{new_value}' is not a document type in the pinned rule set")
        return new_value
    try:
        date.fromisoformat(new_value)
    except ValueError:
        raise ReviewError(f"'{new_value}' is not a valid YYYY-MM-DD date") from None
    doc_type = next((x.value for x in store.values(run_id) if x.doc_id == v.doc_id and x.field == DOCUMENT_TYPE
                     and x.status in ("candidate", "accepted")), None)
    if doc_type in types and v.field not in types[doc_type]["date_fields"]:
        raise ReviewError(f"{v.field} is not a declared date field for {doc_type}")
    return new_value


# ---- the queue (PR-16) ----------------------------------------------------------------------

def review_queue(store: RunStore, run_id: str) -> list[QueueItem]:
    """Items awaiting review, in order: values (by file, type first), then findings (disqualifying first)."""
    state = store.current_state(run_id)
    names = {d.doc_id: d.filename for d in store.documents(run_id)}
    if state is RunState.VALUES_IN_REVIEW:
        vals = [v for v in store.values(run_id) if v.status == "candidate"]
        vals.sort(key=lambda v: (names[v.doc_id], v.field != DOCUMENT_TYPE, v.field))
        return [QueueItem("value", v.value_id, v.doc_id, v.page, f"{names[v.doc_id]}: {v.field}", v.value, v.status)
                for v in vals]
    if state is RunState.FINDINGS_IN_REVIEW:
        fs = [f for f in store.findings(run_id) if f.status == "candidate"]
        fs.sort(key=lambda f: _FINDING_ORDER[f.severity])
        return [QueueItem("finding", f.finding_id, (f.anchors[0]["doc_id"] if f.anchors else None),
                          (f.anchors[0]["page"] if f.anchors else None),
                          f"{f.rule_id or 'unreadable file'}: {f.outcome}" + (f" ({f.severity})" if f.severity else ""),
                          f.statement, f.status) for f in fs]
    return []


# ---- value actions -----------------------------------------------------------------------

def accept_value(store: RunStore, run_id: str, value_id: str, *, reviewer: str) -> None:
    reviewer = _need(reviewer, "reviewer")
    _state(store, run_id, RunState.VALUES_IN_REVIEW)
    v = _value(store, run_id, value_id)
    if v.status != "candidate":
        raise ReviewError(f"value {value_id} is {v.status}; only a candidate can be accepted")
    store.commit_review(run_id, ReviewChange(
        action=ReviewAction("value", value_id, "accept", v.value, v.value, None, reviewer),
        value_status=(value_id, "accepted")))
    _after_change(store, run_id)


def correct_value(store: RunStore, run_id: str, value_id: str, new_value: str, *, reason: str, reviewer: str) -> str:
    """Keep the original as *corrected*; store the reviewer's value beside it as *accepted*. Returns its id."""
    reviewer, reason = _need(reviewer, "reviewer"), _need(reason, "a reason")
    state = _state(store, run_id, RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW)
    v = _value(store, run_id, value_id)
    if v.status not in ("candidate", "accepted"):
        raise ReviewError(f"value {value_id} is {v.status}; correct its replacement instead")
    new_value = _check_new_value(store, run_id, v, str(new_value).strip())
    if new_value == v.value:
        raise ReviewError("the corrected value is the same as the current one; accept it instead")
    new_id = f"{value_id}-c"
    store.commit_review(run_id, ReviewChange(
        action=ReviewAction("value", value_id, "correct", v.value, new_value, reason, reviewer),
        value_status=(value_id, "corrected"),
        new_value=ValueRecord(new_id, v.doc_id, v.page, v.field, new_value, "reviewer", None, "accepted", None,
                              store.current_round(run_id), value_id),
        return_to_values=state is RunState.FINDINGS_IN_REVIEW))
    _after_change(store, run_id)
    return new_id


def reject_value(store: RunStore, run_id: str, value_id: str, *, reason: str, reviewer: str) -> None:
    """A rejected value counts as never proposed (PR-08) and is recorded in the unresolved set."""
    reviewer, reason = _need(reviewer, "reviewer"), _need(reason, "a reason")
    state = _state(store, run_id, RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW)
    v = _value(store, run_id, value_id)
    if v.status not in ("candidate", "accepted"):
        raise ReviewError(f"value {value_id} is {v.status} and cannot be rejected")
    store.commit_review(run_id, ReviewChange(
        action=ReviewAction("value", value_id, "reject", v.value, None, reason, reviewer),
        value_status=(value_id, "rejected"),
        unresolved=UnresolvedEntry(f"{value_id}-rejected", v.doc_id, "value_rejected", v.field, reason),
        return_to_values=state is RunState.FINDINGS_IN_REVIEW))
    _after_change(store, run_id)


def link_unreadable(store: RunStore, run_id: str, doc_id: str, rule_id: str, *, reason: str, reviewer: str) -> None:
    """Record that an unreadable file appears to be a required item. The item becomes unresolved, never satisfied (FR-22)."""
    reviewer, reason = _need(reviewer, "reviewer"), _need(reason, "a reason")
    state = _state(store, run_id, RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW)
    doc = next((d for d in store.documents(run_id) if d.doc_id == doc_id), None)
    if doc is None or doc.read_state != "unreadable":
        raise ReviewError("only an unreadable document of this run can be linked to an item")
    run = store.get_run(run_id)
    rule = next((r for r in load_pinned_rule_set(store, run_id)["rules"] if r["rule_id"] == rule_id), None)
    if rule is None or not rule_applies(rule, run.driver_class, run.medical_variance):
        raise ReviewError(f"{rule_id} is not a required item for this driver")
    if any(l.doc_id == doc_id for l in store.links(run_id)):
        raise ReviewError(f"{doc.filename} is already linked to an item")
    store.commit_review(run_id, ReviewChange(link=(rule_id, doc_id, reason), reviewer=reviewer,
                                             return_to_values=state is RunState.FINDINGS_IN_REVIEW))
    _after_change(store, run_id)


# ---- finding actions ------------------------------------------------------------------------

def _finding_action(store, run_id, finding_id, action, reviewer, reason=None, severity=None, action_text=None):
    _state(store, run_id, RunState.FINDINGS_IN_REVIEW)
    f = _live_finding(store, run_id, finding_id)
    prior = json.dumps({"status": f.status, "severity": f.severity, "action_required": f.action_required})
    if action == "accept":
        if f.status != "candidate":
            raise ReviewError(f"finding {finding_id} is {f.status}; only a candidate can be accepted")
        update, new = (finding_id, "accepted", f.severity, f.action_required), None
    elif action == "reject":
        update, new = (finding_id, "rejected", f.severity, f.action_required), None
    else:
        if f.outcome == "satisfied":
            raise ReviewError("a satisfied finding has no severity or action to correct; correct the value instead")
        if severity not in SEVERITIES:
            raise ReviewError(f"severity must be one of {SEVERITIES}")
        action_text = _need(action_text, "the action required")
        if (severity, action_text) == (f.severity, f.action_required):
            raise ReviewError("nothing changed; accept the finding instead")
        update = (finding_id, "corrected", severity, action_text)
        new = json.dumps({"severity": severity, "action_required": action_text})
    store.commit_review(run_id, ReviewChange(
        action=ReviewAction("finding", finding_id, action, prior, new, reason, reviewer), finding_update=update))


def accept_finding(store: RunStore, run_id: str, finding_id: str, *, reviewer: str) -> None:
    _finding_action(store, run_id, finding_id, "accept", _need(reviewer, "reviewer"))


def correct_finding(store: RunStore, run_id: str, finding_id: str, *, severity: str, action_required: str,
                    reason: str, reviewer: str) -> None:
    """Only severity and action text can change; outcome and citation cannot (PR-17)."""
    _finding_action(store, run_id, finding_id, "correct", _need(reviewer, "reviewer"), _need(reason, "a reason"),
                    severity, action_required)


def reject_finding(store: RunStore, run_id: str, finding_id: str, *, reason: str, reviewer: str) -> None:
    _finding_action(store, run_id, finding_id, "reject", _need(reviewer, "reviewer"), _need(reason, "a reason"))


def finish_review(store: RunStore, run_id: str) -> None:
    """End the review (CP4). Refused while any live finding is still a candidate."""
    _state(store, run_id, RunState.FINDINGS_IN_REVIEW)
    open_items = [f.finding_id for f in store.findings(run_id) if f.status == "candidate"]
    if open_items:
        raise ReviewError(f"{len(open_items)} finding(s) still awaiting review")
    store.advance(run_id, RunState.REVIEWED, detail="review finished")
