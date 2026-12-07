"""Report Composer (A2 7.2, 7.3; FR-07, FR-13, FR-15, FR-16; PR-19, PR-20; CP5, CP6).

``compose`` builds the per-driver gap report from the run's live, reviewed
findings. ``export`` is the only way a report leaves the system: it refuses
while anything is unreviewed or a source file has changed, writes HTML (for
reading) and JSON (for comparison) only inside the report directory, and then
moves the run to *Exported*.

The composer never changes the content, severity, or status of a finding.
"""

from __future__ import annotations

import html
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from .intake import verify_sources
from .preparation import load_pinned_rule_set
from .states import HaltReason, RunState
from .store import RunStore
from .truth import GROUND_TRUTH_FLAG

REPORT_VERSION = 1
NOTICE = ("This report is a reviewable work product, not a qualification decision. "
          "Whether the driver may operate is the carrier's decision.")
SEVERITY_ORDER = {"disqualifying": 0, "recordkeeping": 1, None: 2}


class ExportRefused(RuntimeError):
    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("export refused: " + "; ".join(problems))


# ---- compose --------------------------------------------------------------------

def compose(store: RunStore, run_id: str) -> dict[str, Any]:
    """Build the report as plain data. Contains live accepted and corrected findings only (PR-19)."""
    run = store.get_run(run_id)
    pin = store.rule_set_pin(run_id)
    rules = {r["rule_id"]: r for r in load_pinned_rule_set(store, run_id)["rules"]}
    docs = {d.doc_id: d for d in store.documents(run_id)}
    name = lambda doc_id: docs[doc_id].filename if doc_id else None  # noqa: E731

    live = store.findings(run_id)
    shown = [f for f in live if f.status in ("accepted", "corrected")]
    shown.sort(key=lambda f: SEVERITY_ORDER[f.severity])  # stable: keeps rule order within a severity

    def entry(f):
        return {
            "finding_id": f.finding_id,
            "rule_id": f.rule_id,
            "required_item": rules[f.rule_id]["required_item"] if f.rule_id else "Unreadable file",
            "outcome": f.outcome,
            "severity": f.severity,
            "statement": f.statement,
            "action_required": f.action_required,
            "citation": f"49 CFR {f.citation}",
            "review_status": f.status,
            "sources": [{"doc_id": a["doc_id"], "file": a["filename"], "page": a["page"], "field": a["field"]}
                        for a in f.anchors],
            "governing": name(f.governing_doc),
            "superseded": [name(d) for d in f.superseded],
            "linked": [name(d) for d in f.linked],
        }

    findings = [entry(f) for f in shown if f.outcome != "satisfied"]
    values = store.values(run_id)
    report = {
        "report_version": REPORT_VERSION,
        "notice": NOTICE,
        "run": {
            "run_id": run.run_id,
            "driver_ref": run.driver_ref,
            "driver_class": run.driver_class,
            "medical_variance": run.medical_variance,
            "evaluation_date": run.evaluation_date,
            "evaluation_round": store.current_round(run_id),
            "rule_set": {"id": pin.rule_set_id, "version": pin.rule_set_version, "sha256": pin.rule_set_sha256},
            "model": _model_section(store, run),
            "ocr": _ocr_section(store, run_id),
            "ground_truth_values": sum(1 for v in values if v.flags == GROUND_TRUTH_FLAG),
        },
        "escalation": [
            {"driver_ref": run.driver_ref, **e} for e in findings if e["severity"] == "disqualifying"
        ],
        "findings": findings,
        "satisfied": [entry(f) for f in shown if f.outcome == "satisfied"],
        "unresolved": [
            {"file": name(u.doc_id), "reason": u.reason, "affected_item": u.affected_item, "detail": u.detail}
            for u in store.unresolved(run_id)
        ],
        "unmatched": [name(d) for d in store.unmatched(run_id)],
        "documents": [
            {"doc_id": d.doc_id, "file": d.filename, "type": d.file_type, "read_state": d.read_state,
             "read_reason": d.read_reason, "pages": d.page_count, "sha256": d.sha256}
            for d in docs.values()
        ],
        "review_summary": {
            "actions": store.review_action_counts(run_id),
            "findings_rejected_not_shown": sum(1 for f in live if f.status == "rejected"),
        },
    }
    return report


def _model_section(store: RunStore, run) -> dict[str, Any]:
    ext = store.extraction(run.run_id)
    if ext:
        return {"id": ext.model_id, "version": ext.model_version, "mode": ext.mode, "runtime": ext.runtime,
                "prompt_version": ext.prompt_version}
    return {"id": run.model_id, "version": run.model_version, "mode": None, "runtime": None,
            "prompt_version": run.prompt_version}


def _ocr_section(store: RunStore, run_id: str) -> dict[str, Any] | None:
    prep = store.preparation(run_id)
    return {"engine": prep.ocr_engine, "version": prep.ocr_version, "settings": prep.settings} if prep else None


# ---- export gate and writing ----------------------------------------------------------

def export_problems(store: RunStore, run_id: str) -> list[str]:
    """Everything that blocks export (CP5). Empty means the run may be exported."""
    problems = []
    state = store.current_state(run_id)
    if state is not RunState.REVIEWED:
        problems.append(f"run is in state {state.value if state else 'unregistered'}, not reviewed")
    problems += [f"value {v.value_id} ({v.field}) is still a candidate"
                 for v in store.values(run_id) if v.status == "candidate"]
    problems += [f"finding {f.finding_id} is still a candidate"
                 for f in store.findings(run_id) if f.status == "candidate"]
    return problems


def _inside(directory: Path, filename: str) -> Path:
    """CP6: resolve a report path and refuse anything outside the report directory."""
    root = directory.resolve()
    path = (root / filename).resolve()
    if path.parent != root:
        raise ExportRefused([f"refusing to write outside the report directory: {filename}"])
    return path


def _write_atomic(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=path.suffix)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp, path)


def export(store: RunStore, run_id: str, report_dir: str | Path) -> tuple[Path, Path]:
    """Gate, compose, write <run_id>.html and <run_id>.json, then enter Exported."""
    problems = export_problems(store, run_id)
    if problems:
        raise ExportRefused(problems)
    changed = verify_sources(store, run_id)
    if changed:
        store.halt(run_id, HaltReason.CHECKSUM_CHANGED, "; ".join(changed))
        raise ExportRefused(["run is stale; start a new run"] + changed)

    report = compose(store, run_id)
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_path = _inside(directory, f"{run_id}.json")
    html_path = _inside(directory, f"{run_id}.html")
    _write_atomic(json_path, json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    _write_atomic(html_path, render_html(report))
    store.advance(run_id, RunState.EXPORTED, detail=f"{html_path.name}, {json_path.name}")
    return html_path, json_path


# ---- HTML rendering ---------------------------------------------------------------------

CSS = """
body{font:15px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1d1f;max-width:1000px;margin:24px auto;padding:0 16px}
h1{font-size:22px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 8px;border-bottom:1px solid #ddd;padding-bottom:4px}
.notice{background:#f4f4f6;border-left:4px solid #888;padding:8px 12px;margin:12px 0}
.warn{background:#fff6dd;border-left:4px solid #c90;padding:8px 12px;margin:12px 0}
.escalation{border:2px solid #b00020;border-radius:6px;padding:4px 14px 10px;margin:16px 0;background:#fff5f6}
.escalation h2{color:#b00020;border:0}
.escalation.clear{border-color:#9bbf9b;background:#f5faf5}.escalation.clear h2{color:#2e6b2e}
table{border-collapse:collapse;width:100%;margin:6px 0}th,td{border:1px solid #ddd;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f7f7f9;font-weight:600}td.c{white-space:nowrap}
.sev-disqualifying{color:#b00020;font-weight:600}.sev-recordkeeping{color:#8a5a00;font-weight:600}
.muted{color:#666}.mono{font-family:ui-monospace,Consolas,monospace;font-size:12px}
@media print{.escalation{break-inside:avoid}}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _sources(sources: list[dict]) -> str:
    seen, parts = set(), []
    for s in sources:
        key = (s["file"], s["page"])
        if key not in seen:
            seen.add(key)
            parts.append(f"{_e(s['file'])}" + (f", p.&nbsp;{s['page']}" if s["page"] else ""))
    return "<br>".join(parts) or '<span class="muted">none in folder</span>'


def _finding_rows(findings: list[dict], *, with_severity: bool = True) -> str:
    rows = []
    for f in findings:
        sev = (f'<td class="c sev-{_e(f["severity"])}">{_e(f["severity"])}</td>' if with_severity else "")
        extra = ""
        if f["superseded"]:
            extra += f'<br><span class="muted">Superseded: {_e(", ".join(f["superseded"]))}</span>'
        if f["linked"]:
            extra += f'<br><span class="muted">Reviewer-linked: {_e(", ".join(f["linked"]))}</span>'
        rows.append(f"<tr>{sev}<td>{_e(f['required_item'])}</td><td>{_e(f['statement'])}{extra}</td>"
                    f"<td class=\"c\">{_e(f['citation'])}</td><td>{_sources(f['sources'])}</td>"
                    f"<td class=\"c\">{_e(f['review_status'])}</td></tr>")
    return "".join(rows)


def render_html(report: dict[str, Any]) -> str:
    run = report["run"]
    rs, model = run["rule_set"], run["model"]
    head = ["Severity", "Required item", "Finding and action", "Citation", "Source", "Review"]
    th = lambda cols: "<tr>" + "".join(f"<th>{c}</th>" for c in cols) + "</tr>"  # noqa: E731
    out = [f"<!DOCTYPE html><html lang=\"en\"><head><meta charset=\"utf-8\">"
           f"<title>DQ file gap report: {_e(run['driver_ref'])}</title><style>{CSS}</style></head><body>",
           f"<h1>Driver qualification file gap report: {_e(run['driver_ref'])}</h1>",
           f"<div class=\"notice\">{_e(report['notice'])}</div>"]
    if run["ground_truth_values"]:
        out.append(f"<div class=\"warn\">{run['ground_truth_values']} value(s) in this run came from the "
                   "ground-truth test harness, not from document extraction.</div>")

    out.append("<table>" + "".join(f"<tr><th>{k}</th><td>{v}</td></tr>" for k, v in [
        ("Driver", _e(run["driver_ref"])),
        ("Class / variance", f"{_e(run['driver_class'])} / {'declared' if run['medical_variance'] else 'none'}"),
        ("Evaluation date", _e(run["evaluation_date"])),
        ("Rule set", f"{_e(rs['id'])} v{_e(rs['version'])} <span class=\"mono muted\">{_e(rs['sha256'][:12])}</span>"),
        ("Model / prompt", (f"{_e(model['id'])} <span class=\"mono muted\">{_e(str(model['version'])[:19])}</span>"
                            f" ({_e(model['mode'])}{', ' + _e(model['runtime']) if model['runtime'] else ''})"
                            f" / prompt {_e(model['prompt_version'])}") if model["id"] else "n/a (no model used)"),
        ("OCR", f"{_e(run['ocr']['version'])} (page usable at ≥ {run['ocr']['settings']['min_words']} words, "
                f"confidence ≥ {run['ocr']['settings']['min_confidence']:g})" if run["ocr"] else "n/a"),
        ("Run / round", f"<span class=\"mono\">{_e(run['run_id'])}</span> / {run['evaluation_round']}"),
    ]) + "</table>")

    esc = report["escalation"]
    out.append(f"<section class=\"escalation{'' if esc else ' clear'}\"><h2>Escalation: disqualifying conditions "
               f"({len(esc)})</h2>")
    if esc:
        out.append("<p>Act on these before the driver next operates.</p><table>" + th(head[1:])
                   + _finding_rows(esc, with_severity=False) + "</table>")
    else:
        out.append("<p>No disqualifying condition was found among the reviewed findings.</p>")
    out.append("</section>")

    out.append(f"<h2>Findings by severity ({len(report['findings'])})</h2>")
    out.append(("<table>" + th(head) + _finding_rows(report["findings"]) + "</table>")
               if report["findings"] else "<p>No gaps were found.</p>")

    out.append(f"<h2>Satisfied items ({len(report['satisfied'])})</h2>")
    if report["satisfied"]:
        out.append("<table>" + th(head[1:]) + _finding_rows(report["satisfied"], with_severity=False) + "</table>")

    out.append(f"<h2>Unresolved set ({len(report['unresolved'])})</h2>")
    if report["unresolved"]:
        out.append("<table>" + th(["File", "Reason", "Affected item", "Detail"]) + "".join(
            f"<tr><td>{_e(u['file'])}</td><td>{_e(u['reason'])}</td><td>{_e(u['affected_item'])}</td>"
            f"<td>{_e(u['detail'])}</td></tr>" for u in report["unresolved"]) + "</table>")
    else:
        out.append("<p>Nothing was left unsubstantiated.</p>")

    out.append(f"<h2>Documents not matched to a required item ({len(report['unmatched'])})</h2>")
    out.append("<p>" + (_e(", ".join(report["unmatched"])) or "None.") + "</p>")

    out.append(f"<h2>Documents registered ({len(report['documents'])})</h2><table>"
               + th(["File", "Read state", "Pages", "SHA-256"]) + "".join(
                   f"<tr><td>{_e(d['file'])}</td><td>{_e(d['read_state'])}"
                   + (f" ({_e(d['read_reason'])})" if d["read_reason"] else "")
                   + f"</td><td>{_e(d['pages'])}</td><td class=\"mono\">{_e(d['sha256'][:16])}…</td></tr>"
                   for d in report["documents"]) + "</table>")

    a = report["review_summary"]["actions"]
    out.append("<h2>Review summary</h2><p class=\"muted\">Reviewer actions across all evaluation rounds "
               f"(this report shows round {run['evaluation_round']}).</p><table>"
               + th(["Actions on", "Accept", "Correct", "Reject"])
               + "".join(f"<tr><td>{k}s</td><td>{v['accept']}</td><td>{v['correct']}</td><td>{v['reject']}</td></tr>"
                         for k, v in a.items())
               + f"</table><p class=\"muted\">Rejected findings are not shown: "
                 f"{report['review_summary']['findings_rejected_not_shown']}.</p>")
    out.append("</body></html>\n")
    return "".join(out)
