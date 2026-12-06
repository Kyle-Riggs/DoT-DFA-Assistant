"""OCR wrapper: finding Tesseract, parsing its output, and handling failures."""

import os
import stat
import sys
from pathlib import Path

import pytest
from PIL import Image

from dfa_assistant.ocr import OcrSettings, OcrUnavailable, find_tesseract, ocr_page, parse_tsv, tesseract_version

ROOT = Path(__file__).resolve().parents[1]
POSIX = sys.platform != "win32"

TSV = (
    "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    "1\t1\t0\t0\t0\t0\t0\t0\t100\t100\t-1\t\n"
    "5\t1\t1\t1\t1\t1\t0\t0\t10\t10\t96.5\tMedical\n"
    "5\t1\t1\t1\t1\t2\t0\t0\t10\t10\t30\tExaminer's\n"
    "5\t1\t1\t1\t1\t3\t0\t0\t10\t10\t95\t \n"
    "5\t1\t1\t1\t1\t4\t0\t0\t10\t10\t60\tCertificate\n"
)


def test_parse_tsv_counts_words_and_confident_words():
    s = parse_tsv(TSV, OcrSettings())
    assert (s.words, s.good_words, s.mean_conf) == (3, 2, 62.17)  # blank word ignored; 60 is inclusive
    assert not s.usable(OcrSettings())  # 2 < 5
    assert s.usable(OcrSettings(min_words=2))


def test_parse_tsv_of_a_blank_page():
    s = parse_tsv(TSV.splitlines()[0] + "\n", OcrSettings())
    assert (s.words, s.good_words, s.mean_conf) == (0, 0, None)


# ---- finding the program ----------------------------------------------------------------

def _fake_exe(path: Path, script: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_environment_variable_wins(tmp_path):
    exe = _fake_exe(tmp_path / "custom" / "tesseract.exe")
    assert find_tesseract({"DFA_TESSERACT_CMD": str(exe), "PATH": ""}) == str(exe)


def test_environment_variable_pointing_nowhere_is_an_error(tmp_path):
    with pytest.raises(OcrUnavailable, match="not a file"):
        find_tesseract({"DFA_TESSERACT_CMD": str(tmp_path / "nope.exe"), "PATH": ""})


def test_default_windows_install_folder_is_found_without_path(tmp_path):
    exe = _fake_exe(tmp_path / "Program Files" / "Tesseract-OCR" / "tesseract.exe")
    assert find_tesseract({"ProgramFiles": str(tmp_path / "Program Files"), "PATH": ""}) == str(exe)


def test_per_user_install_folder_is_found(tmp_path):
    exe = _fake_exe(tmp_path / "Local" / "Programs" / "Tesseract-OCR" / "tesseract.exe")
    assert find_tesseract({"LOCALAPPDATA": str(tmp_path / "Local"), "PATH": ""}) == str(exe)


def test_missing_tesseract_explains_how_to_fix(tmp_path):
    with pytest.raises(OcrUnavailable, match="DFA_TESSERACT_CMD"):
        find_tesseract({"PATH": str(tmp_path)})


@pytest.mark.skipif(not POSIX, reason="uses a shell script as a stand-in for tesseract")
def test_failing_ocr_is_reported_on_the_page_not_raised(tmp_path):
    exe = _fake_exe(tmp_path / "tesseract", "#!/bin/sh\necho 'Error: cannot read' >&2\nexit 1\n")
    s = ocr_page(str(exe), Image.new("RGB", (10, 10), "white"), OcrSettings())
    assert s.error.startswith("OCR failed (exit 1)") and not s.usable(OcrSettings())


@pytest.mark.skipif(not POSIX, reason="uses a shell script as a stand-in for tesseract")
def test_version_failure_is_ocr_unavailable(tmp_path):
    exe = _fake_exe(tmp_path / "tesseract", "#!/bin/sh\nexit 3\n")
    with pytest.raises(OcrUnavailable, match="--version failed"):
        tesseract_version(str(exe))


# ---- the real engine, when installed ---------------------------------------------------------

def _installed():
    try:
        return find_tesseract()
    except OcrUnavailable:
        return None


REAL = _installed()


@pytest.mark.skipif(REAL is None, reason="Tesseract is not installed")
def test_real_tesseract_reads_a_legible_page_and_not_an_illegible_one():
    assert tesseract_version(REAL).lower().startswith("tesseract")
    s = OcrSettings()
    with Image.open(ROOT / "fixtures" / "sc01-control" / "medical-certificate.png") as img:
        legible = ocr_page(REAL, img, s)
    with Image.open(ROOT / "fixtures" / "sc03-mixed-deficiencies" / "road-test.png") as img:
        illegible = ocr_page(REAL, img, s)
    assert legible.usable(s) and legible.good_words >= 20
    assert not illegible.usable(s)
