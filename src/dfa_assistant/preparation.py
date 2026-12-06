"""Document Preparation (A2 7.2, 7.7; PR-03, PR-04): pin the rule context, OCR, page anchors.

``prepare`` takes a Registered run to Prepared:

  1. re-checks the folder against registration: a file added or removed halts
     the run (registration mismatch), a changed file halts it (checksum
     changed); both void the run;
  2. finds Tesseract and records its version (if it is missing, nothing changes
     and the run can be prepared later);
  3. validates and pins the rule set with its sha256; a missing or invalid rule
     set halts the run before extraction;
  4. OCRs every page of every readable document and stores per-page statistics
     as page anchors. A document with no usable page becomes *unreadable*
     ("no_usable_text", or "ocr_failed" when every page errored) (PR-04);
  5. records all of that and the move to Prepared in one transaction.

Every later step loads the rule set through ``load_pinned_rule_set``, which
refuses a file that has changed since it was pinned.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml

from .ruleset import RuleSetError, validate_rule_set
from PIL import Image

from .intake import verify_sources
from .ocr import OcrSettings, find_tesseract, ocr_page, tesseract_version
from .states import HaltReason, RunState, TransitionError
from .store import PageRecord, RunStore, StoreError


class PreparationHalted(RuntimeError):
    """The run was halted during preparation; the reason is in the run's state log."""


class RuleSetChanged(StoreError):
    """The pinned rule-set file no longer matches its recorded checksum."""


def _read(path: Path) -> tuple[bytes, dict[str, Any]]:
    data = path.read_bytes()
    return data, validate_rule_set(yaml.safe_load(data))


def pin_rule_set(store: RunStore, run_id: str) -> dict[str, Any]:
    """Validate the run's rule set and pin it; halt the run if it is missing or invalid."""
    path = Path(store.get_run(run_id).rule_set_path)
    try:
        data, rule_set = _read(path)
    except (OSError, yaml.YAMLError, RuleSetError) as exc:
        store.halt(run_id, HaltReason.RULE_SET_INVALID, f"{path}: {exc}")
        raise PreparationHalted(f"rule set {path} is missing or invalid: {exc}") from exc
    store.pin_rule_set(run_id, rule_set_id=rule_set["rule_set_id"], rule_set_version=str(rule_set["version"]),
                       rule_set_sha256=hashlib.sha256(data).hexdigest())
    return rule_set


def load_pinned_rule_set(store: RunStore, run_id: str) -> dict[str, Any]:
    """Return the run's pinned rule set, verifying the file is byte-for-byte the one pinned."""
    pin = store.rule_set_pin(run_id)
    if pin is None:
        raise StoreError(f"run {run_id} has no pinned rule set")
    path = Path(store.get_run(run_id).rule_set_path)
    data, rule_set = _read(path)
    if hashlib.sha256(data).hexdigest() != pin.rule_set_sha256:
        raise RuleSetChanged(f"{path} changed after it was pinned to run {run_id}")
    return rule_set


def page_png(path: Path, page: int) -> bytes:
    """Render one page (1-based) of a registered image file as PNG bytes, in memory only."""
    import io
    with Image.open(path) as img:
        img.seek(page - 1)
        buf = io.BytesIO()
        img.convert("RGB").save(buf, "PNG")
    return buf.getvalue()


NO_USABLE_TEXT = "no_usable_text"
OCR_FAILED = "ocr_failed"


def prepare(store: RunStore, run_id: str, *, settings: OcrSettings | None = None,
            tesseract_cmd: str | None = None) -> dict[str, Any]:
    """Prepare a Registered run (see module docstring). Returns the pinned rule set."""
    settings = settings or OcrSettings()
    state = store.current_state(run_id)
    if state is not RunState.REGISTERED:
        raise TransitionError(f"only a registered run can be prepared (state is {state.value if state else 'none'})")

    differences = verify_sources(store, run_id)
    if differences:
        reason = (HaltReason.CHECKSUM_CHANGED if all(d.endswith("changed since intake") for d in differences)
                  else HaltReason.REGISTRATION_MISMATCH)
        store.halt(run_id, reason, "; ".join(differences))
        raise PreparationHalted(f"folder no longer matches registration: {'; '.join(differences)}")

    cmd = tesseract_cmd or find_tesseract()
    version = tesseract_version(cmd)

    rule_set = load_pinned_rule_set(store, run_id) if store.rule_set_pin(run_id) else pin_rule_set(store, run_id)

    folder = Path(store.get_run(run_id).folder_path)
    pages: list[PageRecord] = []
    unreadable: dict[str, str] = {}
    for doc in store.documents(run_id):
        if doc.read_state != "readable":
            continue
        stats = []
        with Image.open(folder / doc.filename) as img:
            for n in range(doc.page_count or 1):
                img.seek(n)
                s = ocr_page(cmd, img, settings)
                stats.append(s)
                pages.append(PageRecord(doc.doc_id, n + 1, s.words, s.good_words, s.mean_conf, s.usable(settings),
                                        s.error))
        if not any(s.usable(settings) for s in stats):
            unreadable[doc.doc_id] = OCR_FAILED if all(s.error for s in stats) else NO_USABLE_TEXT

    store.record_preparation(run_id, ocr_engine="tesseract", ocr_version=version, settings=settings.as_dict(),
                             pages=pages, unreadable=unreadable)
    return rule_set
