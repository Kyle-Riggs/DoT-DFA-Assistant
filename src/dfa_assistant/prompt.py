"""What the model is asked, and the JSON shape it must answer in (A2 7.2 Extraction; PR-05; NFR-11).

The model may only *propose* a document type and that type's declared dates.
It is offered exactly the pinned rule set's document types plus "unclassified",
and exactly the date fields declared for each type. It never sees the rules,
the evaluation date, the driver class, or anything about satisfaction or
severity, so it cannot decide them (NFR-11).

The prompt text is versioned. Any change to it is a new PROMPT_VERSION, and the
fixture set must be re-run before it is adopted (NFR-14).
"""

from __future__ import annotations

from typing import Any, Mapping

PROMPT_VERSION = "p1"
UNCLASSIFIED = "unclassified"

# Plain-language meaning of each declared date field, so the model can tell the
# governing date from the other dates printed on the same page (e.g. a medical
# certificate's examination date is NOT its expiration date).
FIELD_DESCRIPTIONS = {
    "inquiry_date": "the date the motor vehicle record was requested or produced (inquiry date, date of record, run date)",
    "medical_certification_expiration_date":
        "on a CDLIS motor vehicle record, the date the driver's medical certification expires",
    "review_date": "the date the annual review of the driving record was performed",
    "expiration_date": "the date the certificate expires",
}


def response_schema(rule_set: Mapping[str, Any]) -> dict[str, Any]:
    """JSON schema passed to the model runtime as the required output format."""
    types = list(rule_set["document_types"]) + [UNCLASSIFIED]
    fields = sorted({f for spec in rule_set["document_types"].values() for f in spec["date_fields"]})
    date_item: dict[str, Any] = {
        "type": "object",
        "properties": {
            "field": {"type": "string", "enum": fields} if fields else {"type": "string"},
            "value": {"type": "string", "description": "YYYY-MM-DD"},
            "page": {"type": "integer", "minimum": 1},
        },
        "required": ["field", "value", "page"],
    }
    return {
        "type": "object",
        "properties": {
            "document_type": {"type": "string", "enum": types},
            "type_page": {"type": "integer", "minimum": 1},
            "dates": {"type": "array", "items": date_item},
        },
        "required": ["document_type", "type_page", "dates"],
    }


def build_prompt(rule_set: Mapping[str, Any], page_count: int) -> str:
    lines = [
        "You are reading one document from a motor carrier's driver qualification file.",
        f"The document has {page_count} page(s); the page images follow in order, starting at page 1.",
        "",
        "1. Classify the document as exactly one of these types, or \"unclassified\" if none fits:",
    ]
    for name, spec in rule_set["document_types"].items():
        lines.append(f"   - {name}: {spec['label']}")
    lines += [
        "",
        "2. Report only the dates declared for the type you chose:",
    ]
    for name, spec in rule_set["document_types"].items():
        if spec["date_fields"]:
            described = "; ".join(f"{f} = {FIELD_DESCRIPTIONS.get(f, f.replace('_', ' '))}" for f in spec["date_fields"])
            lines.append(f"   - {name}: {described}")
        else:
            lines.append(f"   - {name}: no dates")
    lines += [
        "",
        "Rules:",
        "- Copy each date exactly as printed and write it as YYYY-MM-DD. Do not calculate or infer a date.",
        "- If a declared date is not printed on the document, leave it out.",
        "- Do not report any other date (for example an examination date, a date signed, or a date of birth).",
        "- Give the page number where the document type is evident (type_page) and where each date is printed.",
        "- Answer with JSON only, in the required format.",
    ]
    return "\n".join(lines)
