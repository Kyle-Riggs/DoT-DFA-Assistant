from datetime import date
from pathlib import Path

import pytest

from dfa_assistant.intake import RunRequest, register
import shutil

import yaml

from dfa_assistant.ocr import OcrUnavailable, find_tesseract
from dfa_assistant.preparation import (
    PreparationHalted,
    RuleSetChanged,
    load_pinned_rule_set,
    pin_rule_set,
    prepare,
)
from dfa_assistant.states import HaltReason, RunState
from dfa_assistant.store import RunStore

ROOT = Path(__file__).resolve().parents[1]
V1 = ROOT / "rulesets" / "v1.yaml"


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def registered_run(store, rule_set_path, folder=ROOT / "fixtures" / "sc01-control", driver_class="non_cdl"):
    req = RunRequest(folder=folder, driver_class=driver_class, medical_variance=False,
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


# ---- prepare(): OCR and page anchors -----------------------------------------------------

def _installed():
    try:
        return find_tesseract()
    except OcrUnavailable:
        return None


TESSERACT = _installed()
needs_ocr = pytest.mark.skipif(TESSERACT is None, reason="Tesseract is not installed")


@pytest.fixture(scope="module")
def manifest():
    with (ROOT / "fixtures" / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def test_missing_ocr_changes_nothing_and_can_be_retried(store, tmp_path):
    run_id = registered_run(store, V1)
    with pytest.raises(OcrUnavailable):
        prepare(store, run_id, tesseract_cmd=str(tmp_path / "no-such-tesseract"))
    assert store.current_state(run_id) is RunState.REGISTERED and store.rule_set_pin(run_id) is None


def test_file_changed_before_preparation_halts_and_voids(store, tmp_path):
    folder = tmp_path / "drv"
    shutil.copytree(ROOT / "fixtures" / "sc01-control", folder)
    run_id = registered_run(store, V1, folder=folder)
    (folder / "application.png").write_bytes(b"changed")
    with pytest.raises(PreparationHalted, match="changed since intake"):
        prepare(store, run_id)
    assert store.state_history(run_id)[-1].halt_reason is HaltReason.CHECKSUM_CHANGED


def test_file_added_before_preparation_is_a_registration_mismatch(store, tmp_path):
    folder = tmp_path / "drv"
    shutil.copytree(ROOT / "fixtures" / "sc01-control", folder)
    run_id = registered_run(store, V1, folder=folder)
    (folder / "late-arrival.png").write_bytes((folder / "application.png").read_bytes())
    with pytest.raises(PreparationHalted, match="added since intake"):
        prepare(store, run_id)
    assert store.state_history(run_id)[-1].halt_reason is HaltReason.REGISTRATION_MISMATCH


def test_invalid_rule_set_halts_preparation(store, tmp_path):
    if TESSERACT is None:
        pytest.skip("Tesseract is not installed")
    run_id = registered_run(store, tmp_path / "missing.yaml")
    with pytest.raises(PreparationHalted):
        prepare(store, run_id)
    assert store.state_history(run_id)[-1].halt_reason is HaltReason.RULE_SET_INVALID


@needs_ocr
def test_prepare_anchors_pages_and_marks_the_illegible_file_unreadable(store):
    run_id = registered_run(store, V1, folder=ROOT / "fixtures" / "sc03-mixed-deficiencies")
    prepare(store, run_id)
    assert store.current_state(run_id) is RunState.PREPARED
    prep = store.preparation(run_id)
    assert prep.ocr_engine == "tesseract" and prep.ocr_version.lower().startswith("tesseract")
    assert prep.settings["min_words"] == 5
    docs = {d.filename: d for d in store.documents(run_id)}
    assert (docs["road-test.png"].read_state, docs["road-test.png"].read_reason) == ("unreadable", "no_usable_text")
    pages = {p.doc_id: p for p in store.pages(run_id)}
    assert len(pages) == len(docs)  # one page anchor per single-page document, the unreadable one included
    assert not pages[docs["road-test.png"].doc_id].usable
    assert all(p.usable for d, p in pages.items() if d != docs["road-test.png"].doc_id)


@needs_ocr
def test_ocr_readability_matches_ground_truth_on_every_fixture(store, manifest):
    """PR-04 on the whole fixture set: illegible files become unreadable; every other readable file, including
    the skewed, low-resolution, and partly obscured scans, stays readable."""
    for fx in manifest["fixtures"]:
        run_id = registered_run(store, V1, folder=ROOT / "fixtures" / fx["id"], driver_class=fx["driver_class"])
        prepare(store, run_id)
        got = {d.filename: d.read_state for d in store.documents(run_id)}
        for entry in fx["documents"]:
            expected = "readable" if entry["read_state"] == "readable" else "unreadable"
            assert got[entry["file"]] == expected, (fx["id"], entry["file"])
