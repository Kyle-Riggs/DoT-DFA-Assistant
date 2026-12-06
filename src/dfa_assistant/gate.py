"""Schema & Source Gate (A2 7.2, 7.7; PR-06, PR-07; FR-12).

Turns one raw model answer for one document into candidate values and
unresolved entries. A candidate is admitted only if:

  * the answer is a JSON object of the required shape,
  * its document type was offered (the pinned types or "unclassified"),
  * each date field is declared for that type,
  * each date is a real calendar date written YYYY-MM-DD,
  * each value names a page that exists in the document (provenance).

Anything else is recorded in the unresolved set with its reason. The gate never
repairs, reformats, or guesses a value. An implausible date is admitted but
flagged for the reviewer (PR-07).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Mapping

from .prompt import UNCLASSIFIED

ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Dates that record something already done (an inquiry, a review) cannot lie after the evaluation date.
EVENT_FIELDS = {"inquiry_date", "review_date"}


class MalformedResponse(ValueError):
    """The answer is not usable at all (not JSON, or not the required shape). Eligible for one retry."""


@dataclass(frozen=True)
class GateValue:
    field: str  # "document_type" or a declared date field
    value: str
    page: int
    flags: str | None = None


@dataclass(frozen=True)
class GateIssue:
    reason: str  # schema_failure | no_page_reference
    affected_item: str | None
    detail: str


@dataclass(frozen=True)
class GateResult:
    values: tuple[GateValue, ...] = ()
    issues: tuple[GateIssue, ...] = ()


def parse_response(raw: str) -> dict[str, Any]:
    """Parse the model's text. Raises MalformedResponse if it is not a JSON object with the three keys."""
    text = raw.strip()
    if text.startswith("```"):  # tolerate a fenced block around otherwise valid JSON; content is not altered
        text = text.strip("`")
        text = text[text.index("\n") + 1:] if "\n" in text else text
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        raise MalformedResponse(f"not JSON: {exc}") from None
    if not isinstance(data, dict) or not {"document_type", "dates"} <= set(data):
        raise MalformedResponse("JSON is not an object with document_type and dates")
    if not isinstance(data["dates"], list):
        raise MalformedResponse("dates is not a list")
    return data


def _page_ok(page: Any, page_count: int) -> bool:
    return isinstance(page, int) and not isinstance(page, bool) and 1 <= page <= page_count


def _plausibility(field: str, d: date, evaluation_date: date) -> str | None:
    if d.year < 1970 or d.year > evaluation_date.year + 10:
        return f"implausible: {field} {d.isoformat()} is far outside the expected range"
    if field in EVENT_FIELDS and d > evaluation_date:
        return f"implausible: {field} {d.isoformat()} is after the evaluation date {evaluation_date.isoformat()}"
    return None


def gate(data: Mapping[str, Any], *, rule_set: Mapping[str, Any], page_count: int,
         evaluation_date: date) -> GateResult:
    """Admit or refuse each part of one parsed answer. Never raises for content problems."""
    types = rule_set["document_types"]
    doc_type = data.get("document_type")
    if not isinstance(doc_type, str) or (doc_type not in types and doc_type != UNCLASSIFIED):
        return GateResult(issues=(GateIssue("schema_failure", "document_type",
                                            f"document type {doc_type!r} was not offered"),))
    type_page = data.get("type_page")
    if not _page_ok(type_page, page_count):
        return GateResult(issues=(GateIssue("no_page_reference", "document_type",
                                            f"document type {doc_type!r} given without a valid page (got {type_page!r})"),))

    values = [GateValue("document_type", doc_type, type_page)]
    issues: list[GateIssue] = []
    if doc_type == UNCLASSIFIED:
        if data["dates"]:
            issues.append(GateIssue("schema_failure", None, "dates given for an unclassified document were ignored"))
        return GateResult(tuple(values), tuple(issues))

    declared = types[doc_type]["date_fields"]
    seen: dict[str, int] = {}
    for item in data["dates"]:
        if isinstance(item, dict) and isinstance(item.get("field"), str):
            seen[item["field"]] = seen.get(item["field"], 0) + 1
    for item in data["dates"]:
        if not isinstance(item, dict) or not isinstance(item.get("field"), str):
            issues.append(GateIssue("schema_failure", None, f"date entry is not an object with a field: {item!r}"))
            continue
        f, v, page = item["field"], item.get("value"), item.get("page")
        if f not in declared:
            issues.append(GateIssue("schema_failure", f, f"{f} is not a declared date field for {doc_type}"))
            continue
        if seen[f] > 1:
            if not any(i.affected_item == f and "more than once" in i.detail for i in issues):
                issues.append(GateIssue("schema_failure", f, f"{f} was given more than once; none was admitted"))
            continue
        if not isinstance(v, str) or not ISO_DATE.match(v):
            issues.append(GateIssue("schema_failure", f, f"{f} value {v!r} is not written YYYY-MM-DD"))
            continue
        try:
            d = date.fromisoformat(v)
        except ValueError:
            issues.append(GateIssue("schema_failure", f, f"{f} value {v!r} is not a real calendar date"))
            continue
        if not _page_ok(page, page_count):
            issues.append(GateIssue("no_page_reference", f, f"{f} value {v} given without a valid page (got {page!r})"))
            continue
        values.append(GateValue(f, v, page, _plausibility(f, d, evaluation_date)))
    return GateResult(tuple(values), tuple(issues))
