"""Document Preparation (A2 7.2): pin the rule context; later, OCR and page anchors.

This first part pins the rule set (PR-03). The file named in the run request is
read, schema- and consistency-checked, and recorded with its sha256. A missing
or invalid rule set halts the run before extraction (A2 7.7). Every later step
loads the rule set through ``load_pinned_rule_set``, which refuses a file that
has changed since it was pinned.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

import yaml

from .ruleset import RuleSetError, validate_rule_set
from .states import HaltReason
from .store import RunStore, StoreError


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
