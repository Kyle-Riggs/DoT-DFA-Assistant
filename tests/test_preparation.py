from datetime import date
from pathlib import Path

import pytest

from dfa_assistant.intake import RunRequest, register
from dfa_assistant.preparation import PreparationHalted, RuleSetChanged, load_pinned_rule_set, pin_rule_set
from dfa_assistant.states import HaltReason, RunState
from dfa_assistant.store import RunStore

ROOT = Path(__file__).resolve().parents[1]
V1 = ROOT / "rulesets" / "v1.yaml"


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def registered_run(store, rule_set_path):
    req = RunRequest(folder=ROOT / "fixtures" / "sc01-control", driver_class="non_cdl", medical_variance=False,
                     evaluation_date="2026-06-15", rule_set_path=rule_set_path)
    return register(store, req, today=date(2026, 6, 15))


def test_valid_rule_set_is_pinned_with_its_checksum(store):
    run_id = registered_run(store, V1)
    rs = pin_rule_set(store, run_id)
    pin = store.rule_set_pin(run_id)
    assert (pin.rule_set_id, pin.rule_set_version) == (rs["rule_set_id"], "1")
    assert len(pin.rule_set_sha256) == 64
    assert load_pinned_rule_set(store, run_id) == rs
    assert Path(store.get_run(run_id).rule_set_path).is_absolute()


@pytest.mark.parametrize("content", [None, "rules: [", "rule_set_id: x\nversion: '1'\n"])
def test_missing_or_invalid_rule_set_halts_the_run(store, tmp_path, content):
    path = tmp_path / "rules.yaml"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    run_id = registered_run(store, path)
    with pytest.raises(PreparationHalted):
        pin_rule_set(store, run_id)
    last = store.state_history(run_id)[-1]
    assert (last.state, last.halt_reason) == (RunState.HALTED, HaltReason.RULE_SET_INVALID)
    assert store.rule_set_pin(run_id) is None


def test_halted_run_resumes_and_pins_once_the_rule_set_is_fixed(store, tmp_path):
    path = tmp_path / "rules.yaml"
    run_id = registered_run(store, path)
    with pytest.raises(PreparationHalted):
        pin_rule_set(store, run_id)
    path.write_bytes(V1.read_bytes())
    assert store.resume(run_id) is RunState.REGISTERED
    pin_rule_set(store, run_id)
    assert store.rule_set_pin(run_id) is not None


def test_rule_set_edited_after_pinning_is_refused(store, tmp_path):
    path = tmp_path / "rules.yaml"
    path.write_bytes(V1.read_bytes())
    run_id = registered_run(store, path)
    pin_rule_set(store, run_id)
    path.write_bytes(V1.read_bytes() + b"\n# edited\n")
    with pytest.raises(RuleSetChanged):
        load_pinned_rule_set(store, run_id)
