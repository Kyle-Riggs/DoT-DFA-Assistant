"""OCR with Tesseract, called as a local program (A2 7.2 Document Preparation; PR-04).

Tesseract is run on this machine (FR-17: nothing leaves it). Each page is sent
to it through standard input, so no page image is written to disk, and only
word counts and confidences come back into the system. The recognised text is
not stored.

Finding the program, in order:
  1. the DFA_TESSERACT_CMD environment variable,
  2. ``tesseract`` on PATH,
  3. the standard Windows install folders (the UB Mannheim installer does not
     always add itself to PATH).
"""

from __future__ import annotations

import csv
import io
import os
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Mapping

from PIL import Image

ENV_VAR = "DFA_TESSERACT_CMD"


class OcrUnavailable(RuntimeError):
    """Tesseract could not be found or started."""


@dataclass(frozen=True)
class OcrSettings:
    """A page is usable when OCR finds at least ``min_words`` words at ``min_confidence`` or above.

    Calibrated on the fixture set: the illegible page yields 0 such words; the
    worst legible degraded scan (skewed, low resolution) yields 26 (Tesseract
    4.1.1 and 5.3.4 agree).
    """
    min_words: int = 5
    min_confidence: float = 60.0
    timeout_s: int = 60
    language: str = "eng"

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class PageStats:
    words: int
    good_words: int
    mean_conf: float | None
    error: str | None = None

    def usable(self, settings: OcrSettings) -> bool:
        return self.error is None and self.good_words >= settings.min_words


def _windows_candidates(env: Mapping[str, str]) -> list[Path]:
    roots = [env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("ProgramW6432")]
    local = env.get("LOCALAPPDATA")
    paths = [Path(r) / "Tesseract-OCR" / "tesseract.exe" for r in roots if r]
    if local:
        paths += [Path(local) / "Programs" / "Tesseract-OCR" / "tesseract.exe",
                  Path(local) / "Tesseract-OCR" / "tesseract.exe"]
    return paths


def find_tesseract(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    configured = env.get(ENV_VAR)
    if configured:
        if Path(configured).is_file():
            return configured
        raise OcrUnavailable(f"{ENV_VAR} is set to {configured!r}, which is not a file")
    on_path = shutil.which("tesseract", path=env.get("PATH"))
    if on_path:
        return on_path
    for candidate in _windows_candidates(env):
        if candidate.is_file():
            return str(candidate)
    raise OcrUnavailable(
        f"Tesseract was not found. Install it, add it to PATH, or set {ENV_VAR} to the full path of tesseract(.exe).")


def tesseract_version(cmd: str) -> str:
    """First line of ``tesseract --version``, e.g. 'tesseract 5.3.4'."""
    try:
        out = subprocess.run([cmd, "--version"], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise OcrUnavailable(f"could not run {cmd}: {exc}") from exc
    text = (out.stdout or out.stderr).decode("utf-8", "replace").strip()
    if out.returncode != 0 or not text:
        raise OcrUnavailable(f"{cmd} --version failed (exit {out.returncode})")
    return text.splitlines()[0].strip()


def parse_tsv(tsv: str, settings: OcrSettings) -> PageStats:
    """Count recognised words (TSV level 5) and those at or above the confidence threshold."""
    confs = []
    for row in csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE):
        if row.get("level") == "5" and (row.get("text") or "").strip():
            try:
                confs.append(float(row["conf"]))
            except (TypeError, ValueError):
                continue
    good = sum(1 for c in confs if c >= settings.min_confidence)
    return PageStats(len(confs), good, round(sum(confs) / len(confs), 2) if confs else None)


def ocr_page(cmd: str, image: Image.Image, settings: OcrSettings) -> PageStats:
    """OCR one page image. A failure on the page is reported in ``error``, not raised."""
    buf = io.BytesIO()
    image.convert("RGB").save(buf, "PNG")
    try:
        out = subprocess.run([cmd, "stdin", "stdout", "-l", settings.language, "tsv"], input=buf.getvalue(),
                             capture_output=True, timeout=settings.timeout_s)
    except subprocess.TimeoutExpired:
        return PageStats(0, 0, None, f"OCR timed out after {settings.timeout_s}s")
    except OSError as exc:
        raise OcrUnavailable(f"could not run {cmd}: {exc}") from exc
    if out.returncode != 0:
        msg = out.stderr.decode("utf-8", "replace").strip().splitlines()
        return PageStats(0, 0, None, f"OCR failed (exit {out.returncode}): {msg[-1] if msg else ''}"[:300])
    return parse_tsv(out.stdout.decode("utf-8", "replace"), settings)
