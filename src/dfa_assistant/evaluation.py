"""Rule Evaluation: a deterministic engine over validated values (A2 7.2, PR-08 to PR-15).

The engine is a pure function. It reads only validated document types and
dates, the pinned rule set, the evaluation date, and the class and variance
from the run request. It never calls a model. Identical input gives identical
output (E-03). Outcomes, in the order PR-12 tests them:

  satisfied    a governing document is present and current
  out_of_date  a governing document is present but not current
  unresolved   a document of a satisfying type has a required date the reviewer
               rejected, or the reviewer linked an unreadable file to the item
  missing      none of the above

Each unreadable file also yields its own *unreadable* finding (PR-12, FR-04).
Severity and citation are copied from the rule (PR-13); statements come from
fixed templates (PR-14).
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping

SATISFIED, OUT_OF_DATE, UNRESOLVED, MISSING, UNREADABLE = (
    "satisfied", "out_of_date", "unresolved", "missing", "unreadable")
DISQUALIFYING = "disqualifying"
RECORDKEEPING = "recordkeeping"
UNCLASSIFIED = "unclassified"
GENERAL_CITATION = "§ 391.51(b)"


# ---- inputs -----------------------------------------------------------------

@dataclass(frozen=True)
class DatedValue:
    value: date
    page: int


@dataclass(frozen=True)
class EvalDocument:
    """One registered document, as evaluation sees it: validated values only."""
    doc_id: str
    filename: str
    readable: bool
    read_reason: str | None = None
    doc_type: str | None = None  # validated type; None if never validated or rejected
    type_page: int | None = None
    dates: Mapping[str, DatedValue] = field(default_factory=dict)  # validated dates only
    rejected_fields: frozenset[str] = frozenset()  # date fields whose only value was rejected


@dataclass(frozen=True)
class Link:
    """A reviewer's statement that an unreadable document appears to be the given item (FR-22)."""
    rule_id: str
    doc_id: str


# ---- outputs ----------------------------------------------------------------

@dataclass(frozen=True)
class Anchor:
    doc_id: str
    filename: str
    page: int | None
    field: str | None = None


@dataclass(frozen=True)
class Finding:
    rule_id: str | None  # None for an unreadable-file finding
    doc_id: str | None  # set for an unreadable-file finding
    citation: str
    outcome: str
    severity: str | None
    statement: str
    action: str | None
    anchors: tuple[Anchor, ...]
    governing: str | None = None  # doc_id
    superseded: tuple[str, ...] = ()  # doc_ids
    linked: tuple[str, ...] = ()  # doc_ids

    @property
    def escalates(self) -> bool:
        return self.severity == DISQUALIFYING and self.outcome != SATISFIED


@dataclass(frozen=True)
class Evaluation:
    findings: tuple[Finding, ...]  # rule findings in rule-set order, then unreadable findings
    unmatched: tuple[str, ...]  # readable doc_ids no applicable rule uses

    @property
    def escalation(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.escalates)

    def for_rule(self, rule_id: str) -> Finding:
        return next(f for f in self.findings if f.rule_id == rule_id)


# ---- helpers ----------------------------------------------------------------

def add_months(d: date, months: int) -> date:
    """Calendar month arithmetic; the day is clamped to the month's end (Feb 29 + 12 -> Feb 28)."""
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def rule_applies(rule: Mapping[str, Any], driver_class: str, medical_variance: bool) -> bool:
    applies = rule["applies_to"]
    return (applies == "both" or applies == driver_class
            or (applies == "variance_declared" and medical_variance))


def required_fields(rule: Mapping[str, Any]) -> list[str]:
    """Date fields a document must carry, validated, to be considered for the rule."""
    fields = []
    if rule["selection"]:
        fields.append(rule["selection"]["by"])
    if rule["currency"]["kind"] != "none" and rule["currency"]["date_field"] not in fields:
        fields.append(rule["currency"]["date_field"])
    return fields


def _currency(rule: Mapping[str, Any], doc: EvalDocument, evaluation_date: date) -> tuple[bool, str]:
    """Return (is_current, condition text). Both bounds are inclusive (PR-11)."""
    cur = rule["currency"]
    if cur["kind"] == "none":
        return True, "present"
    d = doc.dates[cur["date_field"]].value
    if cur["kind"] == "expiration":
        return (evaluation_date <= d,
                f"expires {d.isoformat()}" if evaluation_date <= d else f"expired {d.isoformat()}")
    limit = add_months(d, cur["months"])
    if evaluation_date <= limit:
        return True, f"dated {d.isoformat()}, current through {limit.isoformat()}"
    return False, f"dated {d.isoformat()}, more than {cur['months']} months before {evaluation_date.isoformat()}"


# ---- statement templates (PR-14) ------------------------------------------------

def _action(outcome: str, severity: str | None, item: str) -> str | None:
    item = item[0].lower() + item[1:]
    if outcome == SATISFIED:
        return None
    if severity == DISQUALIFYING:
        verb = "confirmed" if outcome == UNRESOLVED else "obtained and filed"
        return f"Do not dispatch the driver until a current {item} is {verb}."
    if outcome == MISSING:
        return f"Obtain the {item} and place it in the file."
    if outcome == OUT_OF_DATE:
        return f"Replace with a current {item}."
    return f"Confirm the {item} from a legible source; until then treat it as not on file."


def _statement(item: str, outcome: str, condition: str, citation: str, action: str | None) -> str:
    text = f"{item}: {condition}."
    if action:
        text += f" Action: {action}"
    return f"{text} [49 CFR {citation}]"


# ---- the engine ---------------------------------------------------------------

def _sort_key(doc: EvalDocument) -> tuple[str, str]:
    return (doc.filename, doc.doc_id)


def _evaluate_rule(rule, docs, evaluation_date, links_by_rule) -> Finding:
    rid, citation, item = rule["rule_id"], rule["citation"], rule["required_item"]
    fields = required_fields(rule)
    of_type = sorted((d for d in docs if d.readable and d.doc_type in rule["satisfied_by"]), key=_sort_key)
    qualifying = [d for d in of_type if all(f in d.dates for f in fields)]
    pending = [d for d in of_type if any(f in d.rejected_fields and f not in d.dates for f in fields)]
    linked = tuple(sorted(links_by_rule.get(rid, ())))

    if qualifying:
        sel = rule["selection"]
        if sel:
            # Stable sort keeps filename order among ties, so the choice is deterministic.
            qualifying.sort(key=lambda d: d.dates[sel["by"]].value, reverse=(sel["order"] == "latest"))
        governing, others = qualifying[0], qualifying[1:]
        current, condition = _currency(rule, governing, evaluation_date)
        outcome = SATISFIED if current else OUT_OF_DATE
        severity = None if current else rule["severity_if_out_of_date"]
        condition = f"{condition} ({governing.filename})"
        anchors = [Anchor(governing.doc_id, governing.filename, governing.type_page, "document_type")]
        anchors += [Anchor(governing.doc_id, governing.filename, governing.dates[f].page, f) for f in fields]
        superseded = tuple(d.doc_id for d in others)
        gov_id = governing.doc_id
    else:
        gov_id, superseded = None, ()
        if pending or linked:
            outcome, severity = UNRESOLVED, rule["severity_if_missing"]
            names = [d.filename for d in pending]
            names += [f"{fn} (unreadable, linked by reviewer)" for fn in
                      (next(d.filename for d in docs if d.doc_id == l) for l in linked)]
            condition = "present but not confirmed: " + ", ".join(names)
            anchors = [Anchor(d.doc_id, d.filename, d.type_page, "document_type") for d in pending]
            anchors += [Anchor(l, next(d.filename for d in docs if d.doc_id == l), None) for l in linked]
        else:
            outcome, severity = MISSING, rule["severity_if_missing"]
            condition = "not found in the driver qualification file"
            anchors = []
    action = _action(outcome, severity, item)
    return Finding(rid, None, citation, outcome, severity, _statement(item, outcome, condition, citation, action),
                   action, tuple(anchors), gov_id, superseded, linked)


def _unreadable_finding(doc: EvalDocument, linked_rule: Mapping[str, Any] | None) -> Finding:
    citation = linked_rule["citation"] if linked_rule else GENERAL_CITATION
    reason = doc.read_reason or "unreadable"
    action = "Obtain a legible copy and replace the file."
    linked = (f" The reviewer linked it to {linked_rule['rule_id']} ({linked_rule['required_item']}); "
              "that item is reported unresolved." if linked_rule else "")
    statement = (f"File {doc.filename} could not be read ({reason.replace('_', ' ')}).{linked} "
                 f"It cannot satisfy any requirement. Action: {action} [49 CFR {citation}]")
    return Finding(None, doc.doc_id, citation, UNREADABLE, RECORDKEEPING, statement, action,
                   (Anchor(doc.doc_id, doc.filename, None),))


def evaluate(rule_set: Mapping[str, Any], *, driver_class: str, medical_variance: bool,
             evaluation_date: date, documents: list[EvalDocument], links: list[Link] = ()) -> Evaluation:
    """Evaluate one driver's validated documents against the pinned rule set."""
    docs = sorted(documents, key=_sort_key)
    by_id = {d.doc_id: d for d in docs}
    rules = [r for r in rule_set["rules"] if rule_applies(r, driver_class, medical_variance)]
    rule_by_id = {r["rule_id"]: r for r in rules}

    links_by_rule: dict[str, list[str]] = {}
    linked_rule_of_doc: dict[str, str] = {}
    for link in links:
        if link.rule_id not in rule_by_id:
            raise ValueError(f"link names a rule that does not apply to this run: {link.rule_id}")
        if link.doc_id not in by_id or by_id[link.doc_id].readable:
            raise ValueError(f"a link must name an unreadable document of this run: {link.doc_id}")
        links_by_rule.setdefault(link.rule_id, []).append(link.doc_id)
        linked_rule_of_doc[link.doc_id] = link.rule_id

    findings = [_evaluate_rule(r, docs, evaluation_date, links_by_rule) for r in rules]
    findings += [_unreadable_finding(d, rule_by_id.get(linked_rule_of_doc.get(d.doc_id)))
                 for d in docs if not d.readable]

    used_types = {t for r in rules for t in r["satisfied_by"]}
    unmatched = tuple(d.doc_id for d in docs
                      if d.readable and (d.doc_type is None or d.doc_type == UNCLASSIFIED or d.doc_type not in used_types))
    return Evaluation(tuple(findings), unmatched)
