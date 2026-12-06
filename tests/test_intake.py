from datetime import date
from pathlib import Path

import pytest
import yaml

from dfa_assistant.intake import RequestError, RunRequest, register, sha256_of, verify_sources
from dfa_assistant.states import RunState
from dfa_assistant.store import RunStore

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "fixtures"
TODAY = date(2026, 6, 15)


@pytest.fixture(scope="module")
def manifest():
    with (FIXTURES / "manifest.yaml").open(encoding="utf-8") as fh:
        return yaml.safe_load(fh)


@pytest.fixture
def store(tmp_path):
    s = RunStore(tmp_path / "carrier.sqlite")
    yield s
    s.close()


def request(folder, **over):
    args = dict(folder=folder, driver_class="cdl", medical_variance=False,
                evaluation_date="2026-06-15", rule_set_path=ROOT / "rulesets" / "v1.yaml")
    args.update(over)
    return RunRequest(**args)


# ---- normal path over the whole fixture set --------------------------------

def test_every_fixture_registers_one_record_per_file_with_the_expected_read_state(store, manifest):
    intake_unreadable = {"corrupt": "corrupt", "zero_byte": "zero_byte"}
    for fx in manifest["fixtures"]:
        folder = FIXTURES / fx["id"]
        run_id = register(store, request(folder, driver_class=fx["driver_class"],
                                         medical_variance=fx["medical_variance"]), today=TODAY)
        docs = {d.filename: d for d in store.documents(run_id)}
        files_on_disk = [p for p in folder.rglob("*") if p.is_file()]
        assert len(docs) == len(files_on_disk) == len(fx["documents"]), fx["id"]
        for expected in fx["documents"]:
            d = docs[expected["file"]]
            if expected["read_state"] in intake_unreadable:
                assert (d.read_state, d.read_reason) == ("unreadable", intake_unreadable[expected["read_state"]]), d
                assert d.page_count is None
            else:  # readable and illegible both open; OCR decides illegible later
                assert (d.read_state, d.read_reason, d.page_count) == ("readable", None, 1), d
        assert store.current_state(run_id) is RunState.REGISTERED


def test_run_record_takes_class_variance_and_driver_ref_from_the_request(store, manifest):
    fx = next(f for f in manifest["fixtures"] if "true_class" in f)  # documents suggest another class
    run_id = register(store, request(FIXTURES / fx["id"], driver_class=fx["driver_class"], medical_variance=True),
                      today=TODAY)
    rec = store.get_run(run_id)
    assert (rec.driver_ref, rec.driver_class, rec.medical_variance) == (fx["id"], fx["driver_class"], True)
    assert rec.evaluation_date == "2026-06-15"


def test_checksums_and_sizes_are_recorded(store, manifest):
    fx = manifest["fixtures"][0]
    run_id = register(store, request(FIXTURES / fx["id"]), today=TODAY)
    for d in store.documents(run_id):
        path = FIXTURES / fx["id"] / d.filename
        assert d.sha256 == sha256_of(path) and d.size_bytes == path.stat().st_size


# ---- exception path: files ----------------------------------------------------

def _png(path):
    """Copy a known-good fixture page to path."""
    src = next(p for p in sorted(FIXTURES.glob("*/*.png")) if p.stat().st_size > 0)
    path.write_bytes(src.read_bytes())
    return path


def test_bad_files_are_registered_unreadable_and_the_run_continues(store, tmp_path):
    folder = tmp_path / "drv-x"
    (folder / "sub").mkdir(parents=True)
    good = _png(folder / "good.png")
    (folder / "truncated.png").write_bytes(good.read_bytes()[:200])
    (folder / "notes.txt").write_text("hello")
    (folder / "locked.pdf").write_bytes(b"%PDF-1.7\n1 0 obj << /Encrypt 2 0 R >> endobj\n%%EOF")
    (folder / "plain.pdf").write_bytes(b"%PDF-1.7\n%%EOF")
    (folder / "fake.pdf").write_bytes(b"not a pdf")
    (folder / "empty.jpg").write_bytes(b"")
    (folder / "sub" / "nested.png").write_bytes(good.read_bytes())
    run_id = register(store, request(folder), today=TODAY)
    got = {d.filename: (d.read_state, d.read_reason) for d in store.documents(run_id)}
    assert got == {
        "empty.jpg": ("unreadable", "zero_byte"),
        "fake.pdf": ("unreadable", "corrupt"),
        "good.png": ("readable", None),
        "locked.pdf": ("unreadable", "encrypted"),
        "notes.txt": ("unreadable", "unsupported_type"),
        "plain.pdf": ("unreadable", "unsupported_type"),
        "sub/nested.png": ("readable", None),
        "truncated.png": ("unreadable", "corrupt"),
    }
    assert store.current_state(run_id) is RunState.REGISTERED


def test_intake_does_not_modify_the_folder(store, manifest):
    folder = FIXTURES / manifest["fixtures"][0]["id"]
    before = {p.name: (p.stat().st_mtime_ns, sha256_of(p)) for p in folder.iterdir()}
    register(store, request(folder), today=TODAY)
    assert {p.name: (p.stat().st_mtime_ns, sha256_of(p)) for p in folder.iterdir()} == before


# ---- exception path: request refused ------------------------------------------

@pytest.mark.parametrize("over,message", [
    ({"driver_class": None}, "driver class is missing"),
    ({"driver_class": "hazmat"}, "driver class must be one of"),
    ({"medical_variance": None}, "medical variance must be stated"),
    ({"evaluation_date": "2026-06-16"}, "is in the future"),
    ({"evaluation_date": "06/15/2026"}, "not a valid YYYY-MM-DD"),
    ({"evaluation_date": None}, "evaluation date is missing"),
])
def test_invalid_request_is_refused_before_anything_is_registered(store, tmp_path, over, message):
    with pytest.raises(RequestError, match=message):
        register(store, request(tmp_path, **over), today=TODAY)
    assert store.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 0


def test_missing_or_non_directory_folder_is_refused(store, tmp_path):
    for folder in (tmp_path / "nope", _png(tmp_path / "file.png")):
        with pytest.raises(RequestError, match="not a readable directory"):
            register(store, request(folder), today=TODAY)


def test_every_problem_is_reported_at_once(store, tmp_path):
    with pytest.raises(RequestError) as info:
        register(store, request(tmp_path / "nope", driver_class=None, evaluation_date="2030-01-01"), today=TODAY)
    msg = str(info.value)
    assert "not a readable directory" in msg and "driver class is missing" in msg and "in the future" in msg


def test_verify_sources_reports_changed_removed_and_added_files(store, tmp_path):
    folder = tmp_path / "drv"
    folder.mkdir()
    for n in ("a.png", "b.png", "c.png"):
        _png(folder / n)
    run_id = register(store, request(folder), today=TODAY)
    assert verify_sources(store, run_id) == []
    (folder / "a.png").write_bytes(b"tampered")
    (folder / "b.png").rename(folder / "b-renamed.png")
    assert verify_sources(store, run_id) == [
        "a.png: changed since intake", "b.png: removed since intake", "b-renamed.png: added since intake"]
