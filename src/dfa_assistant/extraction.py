"""Extraction Service: ask the model, gate the answers, store candidates (A2 7.2, 7.7; PR-05, PR-06).

``extract_run`` takes a Prepared run to Values in review:

  * checks the model is available first; if not, the run halts in Prepared and
    can resume (A2 7.7);
  * for each readable document, sends its page images with the versioned prompt
    and the JSON schema built from the pinned rule set (PR-05);
  * a timeout, runtime error, or malformed answer gets one retry; a second
    failure records an unresolved entry "extraction_failed" for that document;
  * every answer passes the schema & source gate; admitted values are stored as
    *candidates* with the model id and version (NFR-13), refused parts as
    unresolved entries with their reason;
  * everything is stored, and the run moves to Values in review, in one
    transaction. If the model becomes unavailable part-way, nothing is stored
    and the run halts so it can resume from Prepared.

If no value needs review (e.g. every file was unreadable), evaluation runs at once.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from .evaluation_run import evaluate_run
from .gate import MalformedResponse, gate, parse_response
from .model import ModelClient, ModelError, ModelUnavailable
from .preparation import load_pinned_rule_set, page_png
from .prompt import PROMPT_VERSION, build_prompt, response_schema
from .states import HaltReason, RunState, TransitionError
from .store import RunStore, UnresolvedEntry, ValueRecord

MAX_ATTEMPTS = 2  # the first try and one retry (A2 7.7)


class ExtractionHalted(RuntimeError):
    """The model runtime was unavailable; the run is Halted and can resume from Prepared."""


def extract_run(store: RunStore, run_id: str, client: ModelClient) -> int:
    """Extract candidates for every readable document. Returns the number of candidate values stored."""
    state = store.current_state(run_id)
    if state is not RunState.PREPARED:
        raise TransitionError(f"only a prepared run can be extracted (state is {state.value if state else 'none'})")
    try:
        info = client.info()
    except ModelUnavailable as exc:
        store.halt(run_id, HaltReason.MODEL_UNAVAILABLE, str(exc))
        raise ExtractionHalted(str(exc)) from exc

    rule_set = load_pinned_rule_set(store, run_id)
    run = store.get_run(run_id)
    evaluation_date = date.fromisoformat(run.evaluation_date)
    folder = Path(run.folder_path)
    schema = response_schema(rule_set)
    provenance = f"{info.model_id}@{info.model_version}"

    values: list[ValueRecord] = []
    unresolved: list[UnresolvedEntry] = []
    for doc in store.documents(run_id):
        if doc.read_state != "readable":
            continue
        pages = doc.page_count or 1
        images = [page_png(folder / doc.filename, n) for n in range(1, pages + 1)]
        prompt = build_prompt(rule_set, pages)
        data, failures = None, []
        for _ in range(MAX_ATTEMPTS):
            try:
                data = parse_response(client.generate(doc.sha256, prompt, images, schema))
                break
            except (ModelError, MalformedResponse) as exc:
                failures.append(str(exc))
            except ModelUnavailable as exc:
                store.halt(run_id, HaltReason.MODEL_UNAVAILABLE, f"{doc.filename}: {exc}")
                raise ExtractionHalted(str(exc)) from exc
        if data is None:
            unresolved.append(UnresolvedEntry(f"{doc.doc_id}-u00", doc.doc_id, "extraction_failed", None,
                                              " | ".join(failures)[:500]))
            continue
        result = gate(data, rule_set=rule_set, page_count=pages, evaluation_date=evaluation_date)
        for n, v in enumerate(result.values):
            values.append(ValueRecord(f"{doc.doc_id}-m{n:02d}", doc.doc_id, v.page, v.field, v.value, "model",
                                      provenance, "candidate", v.flags, 0))
        for n, issue in enumerate(result.issues, start=1):
            unresolved.append(UnresolvedEntry(f"{doc.doc_id}-u{n:02d}", doc.doc_id, issue.reason,
                                              issue.affected_item, issue.detail))

    store.record_extraction(run_id, model_id=info.model_id, model_version=info.model_version, mode=info.mode,
                            runtime=info.runtime_version, prompt_version=PROMPT_VERSION,
                            values=values, unresolved=unresolved)
    if not values:
        evaluate_run(store, run_id)
    return len(values)
