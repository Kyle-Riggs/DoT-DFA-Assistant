"""The dfa command line: normal and exception paths, record, and accuracy (E-05)."""

import hashlib
import json
import shutil
from pathlib import Path

import pytest
import yaml

from dfa_assistant.cli import main, measure
from dfa_assistant.ocr import OcrUnavailable, find_tesseract
from dfa_assistant.prompt import PROMPT_VERSION
from dfa_assistant.states import RunState
from dfa_assistant.store import RunStore

ROOT = Path(__file__).resolve().parents[1]
RULES = str(ROOT / "rulesets" / "v1.yaml")


def _tesseract():
    try:
        return find_tesseract()
    except OcrUnavailable:
        return None


needs_ocr = pytest.mark.skipif(_tesseract() is None, reason="Tesseract is not installed")


def truth_replay(path: Path, fixtures: Path, override: dict | None = None) -> Path:
    """A replay file whose answers are the ground truth (optionally with deliberate errors by file sha)."""
    manifest = yaml.safe_load((fixtures / "manifest.yaml").read_text(encoding="utf-8"))
    responses = {}
    for fx in manifest["fixtures"]:
        for e in fx["documents"]:
            if e["read_state"] != "readable":
                continue
            key = hashlib.sha256((fixtures / fx["id"] / e["file"]).read_bytes()).hexdigest()
            responses[key] = json.dumps({"document_type": e["type"], "type_page": 1, "dates": [
                {"field": k, "value": v.isoformat(), "page": 1} for k, v in e["dates"].items()]})
    responses.update(override or {})
    path.write_text(json.dumps({"format": 1, "model_id": "truth", "model_version": "sha256:0", "runtime": "test",
                                "prompt_version": PROMPT_VERSION, "responses": responses}), encoding="utf-8")
    return path


def subset(tmp_path: Path, ids: list[str]) -> Path:
    """A fixtures folder holding only some fixtures, with a manifest to match."""
    manifest = yaml.safe_load((ROOT / "fixtures" / "manifest.yaml").read_text(encoding="utf-8"))
    out = tmp_path / "fixtures"
    out.mkdir()
    manifest["fixtures"] = [f for f in manifest["fixtures"] if f["id"] in ids]
    manifest.pop("_defs", None)
    (out / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    for fid in ids:
        shutil.copytree(ROOT / "fixtures" / fid, out / fid)
    return out


def store_arg(tmp_path):
    return ["--store", str(tmp_path / "carrier.sqlite")]


def only_run(tmp_path):
    with RunStore(tmp_path / "carrier.sqlite") as s:
        [run_id] = [r[0] for r in s.conn.execute("SELECT run_id FROM runs")]
    return run_id


# ---- normal and exception paths ----------------------------------------------------------------

@needs_ocr
def test_run_registers_prepares_and_extracts_with_a_replay(tmp_path, capsys):
    replay = truth_replay(tmp_path / "replay.json", ROOT / "fixtures")
    code = main(store_arg(tmp_path) + ["run", str(ROOT / "fixtures" / "sc03-mixed-deficiencies"),
                                       "--class", "non_cdl", "--date", "2026-06-15", "--rules", RULES,
                                       "--replay", str(replay)])
    out = capsys.readouterr().out
    assert code == 0 and "values_in_review" in out and "road-test.png (no_usable_text)" in out
    assert "dfa review" in out
    run_id = only_run(tmp_path)
    assert main(store_arg(tmp_path) + ["export", run_id]) == 2  # not reviewed yet: refused
    assert "export refused" in capsys.readouterr().err
    assert main(store_arg(tmp_path) + ["status", run_id]) == 0
    assert "history" in capsys.readouterr().out


@needs_ocr
def test_model_not_running_halts_and_resume_carries_on(tmp_path, capsys):
    replay = truth_replay(tmp_path / "replay.json", ROOT / "fixtures")
    code = main(store_arg(tmp_path) + ["run", str(ROOT / "fixtures" / "sc01-control"), "--class", "non_cdl",
                                       "--date", "2026-06-15", "--rules", RULES, "--model", "qwen3-vl:8b-instruct",
                                       "--ollama-url", "http://127.0.0.1:9"])  # nothing listens on port 9
    captured = capsys.readouterr()
    assert code == 2 and "model_unavailable" in captured.out and "cannot reach" in captured.err
    run_id = only_run(tmp_path)
    assert main(store_arg(tmp_path) + ["resume", run_id, "--replay", str(replay)]) == 0
    assert "resumed into prepared" in capsys.readouterr().out
    with RunStore(tmp_path / "carrier.sqlite") as s:
        assert s.current_state(run_id) is RunState.VALUES_IN_REVIEW


def test_invalid_request_is_refused_with_a_reason(tmp_path, capsys):
    code = main(store_arg(tmp_path) + ["run", str(tmp_path / "nope"), "--class", "cdl", "--date", "2026-06-15",
                                       "--replay", "x.json"])
    assert code == 2 and "not a readable directory" in capsys.readouterr().err


def test_class_is_required():
    with pytest.raises(SystemExit):
        main(["run", "folder", "--replay", "x.json"])


# ---- accuracy (E-05) ----------------------------------------------------------------------------

@needs_ocr
def test_accuracy_of_a_perfect_replay(tmp_path, capsys):
    fixtures = subset(tmp_path, ["sc02a-noncdl-medical-expired", "sc03-mixed-deficiencies"])
    replay = truth_replay(tmp_path / "replay.json", fixtures)
    out = tmp_path / "evidence" / "accuracy"
    assert main(["accuracy", "--replay", str(replay), "--fixtures", str(fixtures), "--rules", RULES,
                 "--out", str(out)]) == 0
    t = json.loads(out.with_suffix(".json").read_text(encoding="utf-8"))["totals"]
    assert t["type_correct"] == t["documents"] == 12 and t["dates_correct"] == t["dates_expected"]
    assert t["false_satisfied"] == 0 and t["outcomes_correct"] == t["outcomes"]
    assert "False satisfied" in out.with_suffix(".md").read_text(encoding="utf-8")


@needs_ocr
def test_accuracy_counts_a_misread_that_would_be_false_satisfied(tmp_path):
    fixtures = subset(tmp_path, ["sc02a-noncdl-medical-expired"])
    med = fixtures / "sc02a-noncdl-medical-expired" / "medical-certificate.png"
    key = hashlib.sha256(med.read_bytes()).hexdigest()
    misread = json.dumps({"document_type": "medical_examiner_certificate", "type_page": 1,
                          "dates": [{"field": "expiration_date", "value": "2027-02-15", "page": 1}]})  # truth 2026-02-15
    result = measure(truth_replay(tmp_path / "replay.json", fixtures, {key: misread}), fixtures, Path(RULES))
    t = result["totals"]
    assert (t["dates_wrong"], t["false_satisfied"]) == (1, 1)
    assert any("expiration_date 2027-02-15, truth 2026-02-15" in e for e in result["errors"])


# ---- record --------------------------------------------------------------------------------------

def test_record_asks_about_every_fixture_page_and_writes_a_replay(tmp_path, capsys):
    from test_model import FakeOllama
    fixtures = subset(tmp_path, ["sc01-control", "sc02a-noncdl-medical-expired"])
    fake = FakeOllama(models=("qwen3-vl:8b-instruct",))
    try:
        out = tmp_path / "replay.json"
        assert main(["record", "--model", "qwen3-vl:8b-instruct", "--ollama-url", fake.url,
                     "--fixtures", str(fixtures), "--rules", RULES, "--out", str(out)]) == 0
    finally:
        fake.close()
    data = json.loads(out.read_text(encoding="utf-8"))
    files = [p for p in fixtures.glob("*/*.png")]
    unique = {hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    assert set(data["responses"]) == unique and len(fake.requests) == len(unique) == len(files)
    assert data["model_version"] == "sha256:abc123" and data["prompt_version"] == PROMPT_VERSION


def test_record_keeps_earlier_answers_and_retries_a_failed_page(tmp_path, capsys):
    from test_model import FakeOllama
    fixtures = subset(tmp_path, ["sc01-control"])
    out = tmp_path / "replay.json"
    fake = FakeOllama(models=("qwen3-vl:8b-instruct",))
    try:
        args = ["record", "--model", "qwen3-vl:8b-instruct", "--ollama-url", fake.url,
                "--fixtures", str(fixtures), "--rules", RULES, "--out", str(out)]
        fake.status = 500  # every request fails: GPU error
        assert main(args) == 1
        assert len(fake.requests) == 14  # 7 pages, each tried twice
        fake.status = 200
        fake.requests.clear()
        assert main(args) == 0
        assert len(fake.requests) == 7
        fake.requests.clear()
        assert main(args) == 0 and fake.requests == []  # everything already recorded: nothing asked
        assert "7 already recorded" in capsys.readouterr().out
    finally:
        fake.close()
    assert len(json.loads(out.read_text(encoding="utf-8"))["responses"]) == 7
