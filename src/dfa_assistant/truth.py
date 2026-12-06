"""Ground-truth harness (A2 build step 3; evidence E-01, E-03).

Stands in for Document Preparation, Extraction, and value review so that Rule
Evaluation and later components can be tested on known-correct values before
those steps exist. It reads a fixture's entry in fixtures/manifest.yaml and:

  * marks each *illegible* file unreadable ("no_usable_text"), as OCR would;
  * pins the run's rule set and moves the run to Prepared;
  * stores every true document type and date on page 1 (fixtures are single-page),
    flagged "ground_truth": by default as *accepted* values (origin "reviewer"),
    or, with ``as_candidates=True``, as *candidate* values (origin "model", model
    id "ground-truth-harness") so the review flow can be exercised;
  * moves the run to Values in review.

Values it writes are labelled, so they can never be mistaken for model output.
"""

from __future__ import annotations

from typing import Any

from .preparation import pin_rule_set
from .states import RunState
from .store import RunStore, ValueRecord

GROUND_TRUTH_FLAG = "ground_truth"
HARNESS_MODEL_ID = "ground-truth-harness"


def load_ground_truth(store: RunStore, run_id: str, fixture: dict[str, Any], *, as_candidates: bool = False) -> None:
    docs = {d.filename: d for d in store.documents(run_id)}
    for entry in fixture["documents"]:
        if entry["read_state"] == "illegible":
            store.mark_unreadable(docs[entry["file"]].doc_id, "no_usable_text")
    pin_rule_set(store, run_id)
    store.advance(run_id, RunState.PREPARED, detail="ground-truth harness: preparation simulated")

    values: list[ValueRecord] = []
    for entry in fixture["documents"]:
        if entry["read_state"] != "readable":
            continue
        doc_id = docs[entry["file"]].doc_id
        fields = [("document_type", entry["type"])] + [(k, v.isoformat()) for k, v in sorted(entry["dates"].items())]
        for n, (field, value) in enumerate(fields):
            if as_candidates:
                values.append(ValueRecord(f"{doc_id}-v{n:02d}", doc_id, 1, field, value, "model", HARNESS_MODEL_ID,
                                          "candidate", GROUND_TRUTH_FLAG, 0))
            else:
                values.append(ValueRecord(f"{doc_id}-v{n:02d}", doc_id, 1, field, value, "reviewer", None,
                                          "accepted", GROUND_TRUTH_FLAG, 0))
    store.add_values(run_id, values)
    store.advance(run_id, RunState.VALUES_IN_REVIEW,
                  detail=f"ground-truth harness: values loaded as {'candidates' if as_candidates else 'accepted'}")
