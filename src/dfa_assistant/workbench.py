"""Review Workbench: a local browser UI over the review service (A2 7.2, I-11, I-12).

The reviewer sees each item beside its source page and accepts, corrects, or
rejects it. All rules live in ``dfa_assistant.review``; this module only
renders pages and forwards form posts.

Safety for a local tool that shows personal documents:
  * binds to 127.0.0.1 only and rejects requests whose Host header is not local
    (guards against DNS rebinding);
  * every form carries a random per-session token (guards against cross-site posts);
  * page images are rendered on request from the registered file of this run,
    looked up by document id, never from a path in the request, and are never
    copied into the store (A2 7.9);
  * all text is HTML-escaped.

Each request opens its own store connection, so the server holds no SQLite
handle across threads.
"""

from __future__ import annotations

import html
import secrets
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse


from . import review
from .preparation import load_pinned_rule_set, page_png
from .report import ExportRefused, export, export_problems
from .states import RunState
from .store import RunStore

LOCAL_HOSTS = ("127.0.0.1", "localhost")

CSS = """
body{font:14px/1.45 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1d1f;margin:0}
header{background:#1f2a3a;color:#fff;padding:10px 18px;display:flex;gap:24px;align-items:baseline;flex-wrap:wrap}
header b{font-size:16px}main{padding:14px 18px}
.msg{padding:8px 12px;margin:0 0 12px;border-left:4px solid #c90;background:#fff6dd}
.ok{border-color:#2e6b2e;background:#f2faf2}
.grid{display:grid;grid-template-columns:minmax(320px,1.2fr) minmax(320px,1fr);gap:18px;align-items:start}
.page{border:1px solid #ccc;background:#fafafa;text-align:center;min-height:200px}
.page img{max-width:100%;height:auto;display:block}
.card{border:1px solid #ddd;border-radius:6px;padding:12px 14px;margin-bottom:14px;overflow-x:auto}
td{overflow-wrap:anywhere}td.nw{white-space:nowrap;overflow-wrap:normal}
.card h3{margin:0 0 8px;font-size:15px}
label{display:block;margin:6px 0 2px;font-weight:600}
input[type=text],input[type=date],select,textarea{width:100%;box-sizing:border-box;padding:5px;font:inherit}
button{margin-top:8px;padding:6px 14px;font:inherit;cursor:pointer}
.accept{background:#2e6b2e;color:#fff;border:0}.reject{background:#b00020;color:#fff;border:0}
table{border-collapse:collapse;width:100%}th,td{border:1px solid #ddd;padding:4px 6px;text-align:left;vertical-align:top}
th{background:#f4f4f6}.muted{color:#666}.cur{background:#eef4ff}
.sev-disqualifying{color:#b00020;font-weight:600}.sev-recordkeeping{color:#8a5a00}
"""


def _e(v) -> str:
    return html.escape("" if v is None else str(v))


class Workbench:
    """Server state for one run: where the store is, who is reviewing, where reports go."""

    def __init__(self, store_path: str | Path, run_id: str, reviewer: str, report_dir: str | Path):
        self.store_path = Path(store_path)
        self.run_id = run_id
        self.reviewer = reviewer
        self.report_dir = Path(report_dir)
        self.token = secrets.token_urlsafe(24)
        with self.open() as store:
            store.get_run(run_id)  # fail fast on a bad run id

    def open(self) -> RunStore:
        return RunStore(self.store_path)


class Handler(BaseHTTPRequestHandler):
    server_version = "DFAWorkbench/1"
    wb: Workbench  # set by make_server

    # ---- plumbing ---------------------------------------------------------------

    def log_message(self, fmt, *args):  # keep the console quiet; nothing personal is logged
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]")
        return host in LOCAL_HOSTS

    def _send(self, status: int, body: bytes, ctype: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'")
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, msg: str = "", ok: bool = False) -> None:
        self.send_response(HTTPStatus.SEE_OTHER)
        self.send_header("Location", "/" + (f"?{'ok' if ok else 'msg'}={quote(msg)}" if msg else ""))
        self.end_headers()

    # ---- GET ---------------------------------------------------------------------

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, b"forbidden host", "text/plain")
        url = urlparse(self.path)
        parts = [p for p in url.path.split("/") if p]
        with self.wb.open() as store:
            if not parts:
                q = parse_qs(url.query)
                body = self._render(store, q.get("msg", [""])[0], q.get("ok", [""])[0], q.get("edit", [""])[0])
                return self._send(200, body.encode("utf-8"), "text/html; charset=utf-8")
            if len(parts) == 3 and parts[0] == "page":
                return self._page_image(store, parts[1], parts[2])
            if parts == ["report"]:
                path = self.wb.report_dir / f"{self.wb.run_id}.html"
                if store.current_state(self.wb.run_id) is RunState.EXPORTED and path.is_file():
                    return self._send(200, path.read_bytes(), "text/html; charset=utf-8")
        self._send(404, b"not found", "text/plain")

    def _page_image(self, store: RunStore, doc_id: str, page: str) -> None:
        doc = next((d for d in store.documents(self.wb.run_id) if d.doc_id == doc_id), None)
        if doc is None or doc.read_state != "readable" or not page.isdigit() or not 1 <= int(page) <= (doc.page_count or 0):
            return self._send(404, b"no such page", "text/plain")
        path = Path(store.get_run(self.wb.run_id).folder_path) / doc.filename
        self._send(200, page_png(path, int(page)), "image/png")

    # ---- POST --------------------------------------------------------------------

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, b"forbidden host", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        if length > 100_000:
            return self._send(413, b"too large", "text/plain")
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()}
        if not secrets.compare_digest(form.get("token", ""), self.wb.token):
            return self._send(403, b"invalid or missing form token", "text/plain")
        run_id, who = self.wb.run_id, self.wb.reviewer
        path = urlparse(self.path).path
        with self.wb.open() as store:
            try:
                if path == "/value":
                    act, item = form.get("action"), form.get("item_id", "")
                    if act == "accept":
                        review.accept_value(store, run_id, item, reviewer=who)
                    elif act == "correct":
                        review.correct_value(store, run_id, item, form.get("new_value", ""),
                                             reason=form.get("reason"), reviewer=who)
                    elif act == "reject":
                        review.reject_value(store, run_id, item, reason=form.get("reason"), reviewer=who)
                    else:
                        raise review.ReviewError("unknown action")
                elif path == "/finding":
                    act, item = form.get("action"), form.get("item_id", "")
                    if act == "accept":
                        review.accept_finding(store, run_id, item, reviewer=who)
                    elif act == "correct":
                        review.correct_finding(store, run_id, item, severity=form.get("severity"),
                                               action_required=form.get("action_required"),
                                               reason=form.get("reason"), reviewer=who)
                    elif act == "reject":
                        review.reject_finding(store, run_id, item, reason=form.get("reason"), reviewer=who)
                    else:
                        raise review.ReviewError("unknown action")
                elif path == "/link":
                    review.link_unreadable(store, run_id, form.get("doc_id", ""), form.get("rule_id", ""),
                                           reason=form.get("reason"), reviewer=who)
                elif path == "/finish":
                    review.finish_review(store, run_id)
                    return self._redirect("Review finished. The run can be exported.", ok=True)
                elif path == "/export":
                    html_path, _ = export(store, run_id, self.wb.report_dir)
                    return self._redirect(f"Exported {html_path.name} and its JSON to the report directory.", ok=True)
                else:
                    return self._send(404, b"not found", "text/plain")
            except (review.ReviewError, ExportRefused) as exc:
                return self._redirect(str(exc))
        self._redirect("Saved.", ok=True)

    # ---- rendering -----------------------------------------------------------------

    def _form(self, action: str, fields: dict, inner: str) -> str:
        hidden = "".join(f'<input type="hidden" name="{_e(k)}" value="{_e(v)}">'
                         for k, v in {"token": self.wb.token, **fields}.items())
        return f'<form method="post" action="{action}">{hidden}{inner}</form>'

    def _render(self, store: RunStore, msg: str, ok: str, edit: str = "") -> str:
        run_id = self.wb.run_id
        run = store.get_run(run_id)
        state = store.current_state(run_id)
        docs = {d.doc_id: d for d in store.documents(run_id)}
        queue = review.review_queue(store, run_id)
        out = [f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>Review: {_e(run.driver_ref)}</title>"
               f"<style>{CSS}</style></head><body><header><b>DQ file review: {_e(run.driver_ref)}</b>"
               f"<span>{_e(run.driver_class)} · variance {'declared' if run.medical_variance else 'none'} · "
               f"evaluated as of {_e(run.evaluation_date)}</span>"
               f"<span>State: <b>{_e(state.value.replace('_', ' ') if state else '-')}</b> · round "
               f"{store.current_round(run_id)} · {len(queue)} item(s) waiting</span>"
               f"<span>Reviewer: {_e(self.wb.reviewer)}</span></header><main>"]
        if msg:
            out.append(f"<div class='msg'>{_e(msg)}</div>")
        unlinked = self._unlinked_unreadable(store, docs)
        if unlinked and state in (RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW):
            names = ", ".join(d.filename for d in unlinked)
            out.append(f"<div class='msg'>{len(unlinked)} file(s) could not be read: {_e(names)}. If one of them "
                       "appears to be a required item, <a href='#unreadable'>link it to that item</a>; the item "
                       "will be reported unresolved, never satisfied.</div>")
        if ok:
            out.append(f"<div class='msg ok'>{_e(ok)}</div>")

        reviewing = state in (RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW)
        changing = next((v for v in store.values(run_id) if v.value_id == edit and v.status == "accepted"),
                        None) if (edit and reviewing) else None
        if changing:
            out.append("<div class='grid' id='change'><div>")
            out.append(self._page_panel(docs, changing.doc_id, changing.page))
            out.append("</div><div>")
            out.append(self._value_card(store, changing.value_id, docs, revisit=True))
            out.append("</div></div>")
        elif queue:
            item = queue[0]
            out.append("<div class='grid'><div>")
            out.append(self._page_panel(docs, item.doc_id, item.page))
            out.append("</div><div>")
            out.append(self._value_card(store, item.item_id, docs) if item.kind == "value"
                       else self._finding_card(store, item, docs))
            out.append("</div></div>")
        elif state is RunState.FINDINGS_IN_REVIEW:
            out.append("<div class='card'><h3>All findings reviewed</h3><p>Finish the review to allow export. "
                       "After this, values and findings can no longer change in this run.</p>"
                       + self._form("/finish", {}, "<button class='accept'>Finish review</button>") + "</div>")
        elif state is RunState.REVIEWED:
            problems = export_problems(store, run_id)
            out.append("<div class='card'><h3>Review complete</h3>"
                       + (f"<p class='muted'>{_e('; '.join(problems))}</p>" if problems else "")
                       + self._form("/export", {}, "<button class='accept'>Export report (HTML + JSON)</button>")
                       + "</div>")
        elif state is RunState.EXPORTED:
            out.append("<div class='card'><h3>Exported</h3><p><a href='/report'>Open the report</a>. "
                       "Any further change needs a new run.</p></div>")
        else:
            out.append(f"<div class='card'><h3>Nothing to review</h3><p>The run is {_e(state.value if state else '-')}."
                       "</p></div>")

        if state in (RunState.VALUES_IN_REVIEW, RunState.FINDINGS_IN_REVIEW):
            out.append(self._link_card(store, docs))
        out.append(self._overview(store, docs, queue, reviewing))
        out.append("</main></body></html>")
        return "".join(out)

    def _page_panel(self, docs, doc_id, page) -> str:
        doc = docs.get(doc_id) if doc_id else None
        if doc is None:
            return "<div class='page'><p class='muted'>No source page: this item is not tied to a document in the folder.</p></div>"
        if doc.read_state != "readable":
            return (f"<div class='page'><p><b>{_e(doc.filename)}</b></p><p class='muted'>Unreadable "
                    f"({_e(doc.read_reason)}); no page can be shown.</p></div>")
        src = f"/page/{quote(doc.doc_id)}/{page or 1}"
        return (f"<div class='page'><img src='{src}' alt='{_e(doc.filename)} page {page or 1}'></div>"
                f"<p class='muted'>{_e(doc.filename)}, page {page or 1} of {doc.page_count} · "
                f"<a href='{src}' target='_blank'>open full size</a></p>")

    def _value_card(self, store, value_id, docs, revisit: bool = False) -> str:
        """The value beside its page. ``revisit``: an already-accepted value the reviewer chose to change."""
        v = next(x for x in store.values(self.wb.run_id) if x.value_id == value_id)
        rs = load_pinned_rule_set(store, self.wb.run_id)
        if v.field == "document_type":
            opts = "".join(f"<option value='{_e(t)}'{' selected' if t == v.value else ''}>{_e(spec['label'])}</option>"
                           for t, spec in rs["document_types"].items())
            opts += f"<option value='unclassified'{' selected' if v.value == 'unclassified' else ''}>Unclassified</option>"
            editor = f"<select name='new_value'>{opts}</select>"
            shown = rs["document_types"].get(v.value, {}).get("label", v.value)
        else:
            editor = f"<input type='date' name='new_value' value='{_e(v.value)}'>"
            shown = v.value
        origin = f"proposed by {_e(v.model_id)}" if v.origin == "model" else "entered by a reviewer"
        flag = " <span class='muted'>(ground-truth harness)</span>" if v.flags == "ground_truth" else ""
        if revisit:
            head = ("<div class='card'><h3>Change an accepted value</h3>"
                    f"<p><b>{_e(docs[v.doc_id].filename)}</b>, page {v.page}<br>{_e(v.field.replace('_', ' '))}: "
                    f"<b>{_e(shown)}</b> (accepted)<br><span class='muted'>{origin}</span>{flag}</p>"
                    "<p class='muted'>Correcting or rejecting it sends the run back to value review. If the rules "
                    "have already run, they run again as a new round; earlier rounds are kept.</p>"
                    "<p><a href='/'>Cancel and go back</a></p>")
        else:
            head = ("<div class='card'><h3>Confirm a value</h3>"
                    f"<p><b>{_e(docs[v.doc_id].filename)}</b>, page {v.page}<br>{_e(v.field.replace('_', ' '))}: "
                    f"<b>{_e(shown)}</b><br><span class='muted'>{origin}</span>{flag}</p>"
                    + self._form("/value", {"item_id": v.value_id, "action": "accept"},
                                 "<button class='accept'>Accept: matches the page</button>"))
        return (head
                + "</div><div class='card'><h3>Correct it</h3>"
                + self._form("/value", {"item_id": v.value_id, "action": "correct"},
                             f"<label>Correct value</label>{editor}<label>Reason (required)</label>"
                             "<input type='text' name='reason'><button>Save correction</button>")
                + "</div><div class='card'><h3>Reject it</h3><p class='muted'>Use when the page does not "
                "show this value. The item it supports will be reported unresolved.</p>"
                + self._form("/value", {"item_id": v.value_id, "action": "reject"},
                             "<label>Reason (required)</label><input type='text' name='reason'>"
                             "<button class='reject'>Reject</button>")
                + "</div>")

    def _unlinked_unreadable(self, store, docs) -> list:
        linked = {l.doc_id for l in store.links(self.wb.run_id)}
        return [d for d in docs.values() if d.read_state != "readable" and d.doc_id not in linked]

    def _applicable_rules(self, store) -> list:
        from .evaluation import rule_applies
        run = store.get_run(self.wb.run_id)
        return [r for r in load_pinned_rule_set(store, self.wb.run_id)["rules"]
                if rule_applies(r, run.driver_class, run.medical_variance)]

    def _contextual_link(self, store, f, docs) -> str:
        """Offer a link right where the reviewer decides: on an unreadable file, or on an item not found."""
        unlinked = self._unlinked_unreadable(store, docs)
        if f.outcome == "unreadable" and f.doc_id in {d.doc_id for d in unlinked}:
            opts = "".join(f"<option value='{_e(r['rule_id'])}'>{_e(r['rule_id'])}: {_e(r['required_item'])}</option>"
                           for r in self._applicable_rules(store))
            return ("<div class='card'><h3>Is this file a required item?</h3><p class='muted'>If the unreadable "
                    "file appears to be one of the required items, link it. That item will be reported unresolved, "
                    "never satisfied. Then review this finding.</p>"
                    + self._form("/link", {"doc_id": f.doc_id},
                                 f"<label>Required item</label><select name='rule_id'>{opts}</select>"
                                 "<label>Reason (required)</label><input type='text' name='reason'>"
                                 "<button>Link file to item</button>") + "</div>")
        if f.outcome == "missing" and f.rule_id and unlinked:
            opts = "".join(f"<option value='{_e(d.doc_id)}'>{_e(d.filename)} ({_e(d.read_reason)})</option>"
                           for d in unlinked)
            return ("<div class='card'><h3>Is one of the unreadable files this item?</h3><p class='muted'>If so, "
                    "link it: the item will be reported unresolved instead of missing, never satisfied.</p>"
                    + self._form("/link", {"rule_id": f.rule_id},
                                 f"<label>Unreadable file</label><select name='doc_id'>{opts}</select>"
                                 "<label>Reason (required)</label><input type='text' name='reason'>"
                                 "<button>Link file to this item</button>") + "</div>")
        return ""

    def _finding_card(self, store, item, docs) -> str:
        f = next(x for x in store.findings(self.wb.run_id) if x.finding_id == item.item_id)
        sev = f"<span class='sev-{_e(f.severity)}'>{_e(f.severity)}</span>" if f.severity else "n/a"
        card = ("<div class='card'><h3>Review a finding</h3>"
                f"<p><b>{_e(f.rule_id or 'Unreadable file')}</b> · outcome <b>{_e(f.outcome.replace('_', ' '))}</b>"
                f" · severity {sev}<br>{_e(f.statement)}</p>"
                + self._form("/finding", {"item_id": f.finding_id, "action": "accept"},
                             "<button class='accept'>Accept</button>") + "</div>")
        card += self._contextual_link(store, f, docs)
        if f.outcome != "satisfied":
            sel = "".join(f"<option{' selected' if s == f.severity else ''}>{s}</option>" for s in review.SEVERITIES)
            card += ("<div class='card'><h3>Correct severity or action</h3><p class='muted'>The outcome and "
                     "citation cannot be changed here; to change them, correct the underlying value.</p>"
                     + self._form("/finding", {"item_id": f.finding_id, "action": "correct"},
                                  f"<label>Severity</label><select name='severity'>{sel}</select>"
                                  f"<label>Action required</label><textarea name='action_required' rows='3'>"
                                  f"{_e(f.action_required)}</textarea><label>Reason (required)</label>"
                                  "<input type='text' name='reason'><button>Save correction</button>") + "</div>")
        card += ("<div class='card'><h3>Reject the finding</h3><p class='muted'>A rejected finding is left out "
                 "of the report and counted in its review summary.</p>"
                 + self._form("/finding", {"item_id": f.finding_id, "action": "reject"},
                              "<label>Reason (required)</label><input type='text' name='reason'>"
                              "<button class='reject'>Reject</button>") + "</div>")
        return card

    def _link_card(self, store, docs) -> str:
        linked = {l.doc_id: l.rule_id for l in store.links(self.wb.run_id)}
        unreadable = [d for d in docs.values() if d.read_state != "readable"]
        if not unreadable:
            return ""
        rules = self._applicable_rules(store)
        rows = []
        for d in unreadable:
            if d.doc_id in linked:
                rows.append(f"<tr><td>{_e(d.filename)}</td><td>{_e(d.read_reason)}</td><td>linked to "
                            f"{_e(linked[d.doc_id])}</td></tr>")
                continue
            opts = "".join(f"<option value='{_e(r['rule_id'])}'>{_e(r['rule_id'])}: {_e(r['required_item'])}</option>"
                           for r in rules)
            form = self._form("/link", {"doc_id": d.doc_id},
                              f"<select name='rule_id'>{opts}</select><input type='text' name='reason' "
                              "placeholder='Reason (required)'><button>Link</button>")
            rows.append(f"<tr><td>{_e(d.filename)}</td><td>{_e(d.read_reason)}</td><td>{form}</td></tr>")
        return ("<div class='card' id='unreadable'><h3>Unreadable files</h3><p class='muted'>If an unreadable file appears to be a "
                "required item, link it. The item will be reported unresolved, never satisfied.</p><table>"
                "<tr><th>File</th><th>Reason</th><th>Link to required item</th></tr>" + "".join(rows) + "</table></div>")

    def _overview(self, store, docs, queue, reviewing: bool = False) -> str:
        current = queue[0].item_id if queue else None
        rows = []
        for f in store.findings(self.wb.run_id):
            cls = " class='cur'" if f.finding_id == current else ""
            rows.append(f"<tr{cls}><td>{_e(f.rule_id or docs[f.doc_id].filename)}</td><td>{_e(f.outcome)}</td>"
                        f"<td class='sev-{_e(f.severity)}'>{_e(f.severity or '')}</td><td>{_e(f.status)}</td></tr>")
        findings = ("<table><tr><th>Item</th><th>Outcome</th><th>Severity</th><th>Review</th></tr>"
                    + "".join(rows) + "</table>") if rows else "<p class='muted'>No evaluation yet.</p>"
        vrows = []
        for v in store.values(self.wb.run_id):
            cls = " class='cur'" if v.value_id == current else ""
            vrows.append(f"<tr{cls}><td>{_e(docs[v.doc_id].filename)}</td><td>{_e(v.field)}</td><td>{_e(v.value)}</td>"
                         f"<td>{_e(v.origin)}{' (harness)' if v.flags == 'ground_truth' else ''}</td><td class='nw'>{_e(v.status)}</td>"
                         + (f"<td class='nw'><a href='/?edit={quote(v.value_id)}#change'>Change</a></td>"
                            if reviewing and v.status == "accepted" else "<td></td>") + "</tr>")
        return ("<div class='grid'><div class='card'><h3>Findings (live round)</h3>" + findings + "</div>"
                "<div class='card'><h3>Values</h3><table><tr><th>File</th><th>Field</th><th>Value</th><th>Origin</th>"
                "<th>Status</th><th></th></tr>" + "".join(vrows) + "</table></div></div>")


def make_server(store_path: str | Path, run_id: str, *, reviewer: str, report_dir: str | Path,
                port: int = 0) -> ThreadingHTTPServer:
    """Create (but do not start) a workbench server on 127.0.0.1. Port 0 picks a free port."""
    if not reviewer or not reviewer.strip():
        raise ValueError("a reviewer name is required")
    wb = Workbench(store_path, run_id, reviewer.strip(), report_dir)
    handler = type("BoundHandler", (Handler,), {"wb": wb})
    return ThreadingHTTPServer(("127.0.0.1", port), handler)
