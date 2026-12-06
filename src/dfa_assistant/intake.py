"""Intake & Registration (A2 7.2, FR-01, FR-04 file level, FR-21, NFR-15).

Validates a run request, then registers every file in the driver folder as one
document record (PR-01). A file that cannot be opened is registered as
*unreadable* with a reason and the run continues; no file is ever omitted.
The folder is opened read-only. Class and variance come from the request and
are never inferred from the documents (PR-02).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from PIL import Image

from .states import RunState
from .store import DocumentRecord, RunStore

DRIVER_CLASSES = ("cdl", "non_cdl")
IMAGE_TYPES = {"png", "jpg", "jpeg", "tif", "tiff"}

# Reasons a file is unreadable at intake. Preparation adds "no_usable_text".
ZERO_BYTE = "zero_byte"
CORRUPT = "corrupt"
ENCRYPTED = "encrypted"
UNSUPPORTED = "unsupported_type"


class RequestError(ValueError):
    """The run request is invalid; the run is refused before anything is registered."""


@dataclass(frozen=True)
class RunRequest:
    folder: Path
    driver_class: str | None
    medical_variance: bool | None
    evaluation_date: str | date | None
    rule_set_path: Path
    driver_ref: str | None = None  # defaults to the folder name
    model_id: str | None = None
    model_version: str | None = None
    prompt_version: str | None = None


def validate_request(req: RunRequest, *, today: date) -> tuple[Path, date]:
    """Return (folder, evaluation_date) or raise RequestError naming every problem."""
    problems: list[str] = []
    folder = Path(req.folder)
    if not folder.is_dir():
        problems.append(f"driver folder is not a readable directory: {folder}")
    else:
        try:
            next(folder.iterdir(), None)
        except OSError as exc:
            problems.append(f"driver folder cannot be listed: {exc}")
    if req.driver_class is None:
        problems.append("driver class is missing (cdl or non_cdl)")
    elif req.driver_class not in DRIVER_CLASSES:
        problems.append(f"driver class must be one of {DRIVER_CLASSES}, got {req.driver_class!r}")
    if not isinstance(req.medical_variance, bool):
        problems.append("medical variance must be stated as true or false")
    eval_date = None
    if req.evaluation_date is None:
        problems.append("evaluation date is missing")
    else:
        try:
            eval_date = (req.evaluation_date if isinstance(req.evaluation_date, date)
                         else date.fromisoformat(str(req.evaluation_date)))
        except ValueError:
            problems.append(f"evaluation date is not a valid YYYY-MM-DD date: {req.evaluation_date!r}")
        else:
            if eval_date > today:
                problems.append(f"evaluation date {eval_date} is in the future (today is {today})")
    if problems:
        raise RequestError("run request refused: " + "; ".join(problems))
    return folder, eval_date


def list_files(folder: Path) -> list[Path]:
    """Every regular file under the folder, in a stable order. Nothing is skipped."""
    return sorted((p for p in folder.rglob("*") if p.is_file()), key=lambda p: p.relative_to(folder).as_posix())


def inspect_file(path: Path) -> tuple[str, str, str | None, int | None]:
    """Return (file_type, read_state, read_reason, page_count) without modifying the file."""
    file_type = path.suffix.lower().lstrip(".") or "none"
    if path.stat().st_size == 0:
        return file_type, "unreadable", ZERO_BYTE, None
    if file_type in IMAGE_TYPES:
        try:
            with Image.open(path) as img:
                img.verify()  # structure and checksums
            with Image.open(path) as img:
                img.load()  # catches truncated pixel data that verify() misses
                pages = getattr(img, "n_frames", 1)
        except Exception:  # Pillow raises many types for a bad file
            return file_type, "unreadable", CORRUPT, None
        return file_type, "readable", None, pages
    if file_type == "pdf":
        with path.open("rb") as fh:
            data = fh.read()
        if not data.startswith(b"%PDF-"):
            return file_type, "unreadable", CORRUPT, None
        if b"/Encrypt" in data:
            return file_type, "unreadable", ENCRYPTED, None
        # PDF page rendering is deferred (fixtures are PNG); see docs/deviations.
        return file_type, "unreadable", UNSUPPORTED, None
    return file_type, "unreadable", UNSUPPORTED, None


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def register(store: RunStore, req: RunRequest, *, today: date | None = None) -> str:
    """Validate the request, create the run, register every file, and enter Registered."""
    folder, eval_date = validate_request(req, today=today or date.today())
    files = list_files(folder)
    run_id = store.create_run(
        driver_ref=req.driver_ref or folder.name,
        driver_class=req.driver_class,
        medical_variance=req.medical_variance,
        evaluation_date=eval_date.isoformat(),
        folder_path=str(folder.resolve()),
        rule_set_path=str(Path(req.rule_set_path).resolve()),
        model_id=req.model_id,
        model_version=req.model_version,
        prompt_version=req.prompt_version,
    )
    docs = []
    for n, path in enumerate(files, start=1):
        file_type, read_state, reason, pages = inspect_file(path)
        docs.append(DocumentRecord(
            doc_id=f"{run_id}-d{n:03d}",
            filename=path.relative_to(folder).as_posix(),
            file_type=file_type,
            size_bytes=path.stat().st_size,
            sha256=sha256_of(path),
            read_state=read_state,
            read_reason=reason,
            page_count=pages,
        ))
    store.add_documents(run_id, docs)
    store.advance(run_id, RunState.REGISTERED, detail=f"{len(docs)} files registered")
    return run_id


def verify_sources(store: RunStore, run_id: str) -> list[str]:
    """Re-check the driver folder against registration. Return every difference; empty means unchanged.

    Used before export (A2 7.7): a changed, removed, or added file makes the run stale.
    """
    folder = Path(store.get_run(run_id).folder_path)
    registered = {d.filename: d for d in store.documents(run_id)}
    on_disk = {p.relative_to(folder).as_posix(): p for p in list_files(folder)} if folder.is_dir() else {}
    problems = []
    for name, doc in sorted(registered.items()):
        path = on_disk.get(name)
        if path is None:
            problems.append(f"{name}: removed since intake")
        elif sha256_of(path) != doc.sha256:
            problems.append(f"{name}: changed since intake")
    problems += [f"{name}: added since intake" for name in sorted(set(on_disk) - set(registered))]
    return problems
