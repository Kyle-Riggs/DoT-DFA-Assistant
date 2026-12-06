"""Command line: ``dfa`` (or ``python -m dfa_assistant``).

  dfa run FOLDER --class cdl|non_cdl [--variance] [--date D] (--replay FILE | --model NAME)
        Register, prepare (OCR), and extract one driver folder. Prints the run id.
  dfa review RUN_ID --reviewer NAME      Open the review workbench in the browser (127.0.0.1).
  dfa export RUN_ID                      Export the reviewed report (HTML + JSON).
  dfa status RUN_ID                      Show the run's state history and counts.
  dfa resume RUN_ID (--replay FILE | --model NAME)
        Resume a halted run (e.g. after starting Ollama) and carry on.
  dfa record --model NAME                Ask the local model about every fixture page once; save a replay file.
  dfa accuracy --replay FILE             Measure a replay file against the fixture ground truth (E-05).

Defaults: store runs/carrier.sqlite, rule set rulesets/v1.yaml, reports in reports/.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import tempfile
import webbrowser
from datetime import date
from pathlib import Path

import yaml

from .evaluation_run import evaluate_run
from .extraction import ExtractionHalted, extract_run
from .intake import RequestError, RunRequest, register
from .model import DEFAULT_URL, ModelUnavailable, OllamaClient, RecordingClient, ReplayClient
from .ocr import OcrUnavailable
from .preparation import PreparationHalted, page_png, prepare
from .prompt import build_prompt, response_schema
from .report import ExportRefused, export
from .review import accept_value, review_queue
from .ruleset import load_rule_set
from .states import RunState, TransitionError
from .store import RunStore, StoreError

DEFAULT_STORE = Path("runs/carrier.sqlite")
DEFAULT_RULES = Path("rulesets/v1.yaml")
DEFAULT_REPORTS = Path("reports")
DEFAULT_FIXTURES = Path("fixtures")


def _replay_name(model: str) -> str:
    return model.replace(":", "_").replace("/", "_") + ".json"


def _client(args) -> object:
    if getattr(args, "replay", None):
        return ReplayClient(args.replay)
    return OllamaClient(args.model, args.ollama_url, timeout_s=args.timeout)


def _open_store(path: Path) -> RunStore:
    path.parent.mkdir(parents=True, exist_ok=True)
    return RunStore(path)


def _summary(store: RunStore, run_id: str) -> str:
    state = store.current_state(run_id)
    docs = store.documents(run_id)
    unreadable = [d for d in docs if d.read_state != "readable"]
    values = store.values(run_id)
    lines = [f"run       {run_id}",
             f"driver    {store.get_run(run_id).driver_ref}",
             f"state     {state.value if state else '-'} (round {store.current_round(run_id)})",
             f"files     {len(docs)} registered, {len(unreadable)} unreadable"
             + (": " + ", ".join(f"{d.filename} ({d.read_reason})" for d in unreadable) if unreadable else ""),
             f"values    {len(values)} ({sum(v.status == 'candidate' for v in values)} awaiting review)",
             f"unresolved {len(store.unresolved(run_id))}"]
    findings = store.findings(run_id)
    if findings:
        esc = [f for f in findings if f.severity == "disqualifying" and f.outcome != "satisfied"]
        lines.append(f"findings  {len(findings)} in the live round, {len(esc)} disqualifying"
                     + (": " + ", ".join(f.rule_id or "?" for f in esc) if esc else ""))
    last = store.state_history(run_id)[-1] if store.state_history(run_id) else None
    if last and last.state is RunState.HALTED:
        lines.append(f"halted    {last.halt_reason.value}: {last.detail}")
    return "\n".join(lines)


def _continue(store: RunStore, run_id: str, args) -> None:
    """Carry a run forward from Registered or Prepared as far as it can go without a reviewer."""
    if store.current_state(run_id) is RunState.REGISTERED:
        prepare(store, run_id)
    if store.current_state(run_id) is RunState.PREPARED:
        extract_run(store, run_id, _client(args))


# ---- commands ------------------------------------------------------------------------------

def cmd_run(args) -> int:
    req = RunRequest(folder=Path(args.folder), driver_class=args.driver_class, medical_variance=args.variance,
                     evaluation_date=args.date, rule_set_path=Path(args.rules), driver_ref=args.driver_ref)
    with _open_store(Path(args.store)) as store:
        run_id = register(store, req)
        print(f"registered {run_id}")
        try:
            _continue(store, run_id, args)
        finally:
            print(_summary(store, run_id))
    print(f"\nNext: dfa review {run_id} --reviewer \"Your Name\"")
    return 0


def cmd_resume(args) -> int:
    with _open_store(Path(args.store)) as store:
        if store.current_state(args.run_id) is RunState.HALTED:
            print(f"resumed into {store.resume(args.run_id).value}")
        try:
            _continue(store, args.run_id, args)
        finally:
            print(_summary(store, args.run_id))
    return 0


def cmd_status(args) -> int:
    with _open_store(Path(args.store)) as store:
        print(_summary(store, args.run_id))
        print("\nhistory")
        for e in store.state_history(args.run_id):
            extra = f" [{e.halt_reason.value}]" if e.halt_reason else ""
            print(f"  {e.at}  {e.state.value}{extra}  {e.detail or ''}")
    return 0


def cmd_review(args) -> int:
    from .workbench import make_server
    server = make_server(Path(args.store), args.run_id, reviewer=args.reviewer, report_dir=Path(args.reports),
                         port=args.port)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Review workbench for {args.run_id}: {url}\n(local only; press Ctrl+C to stop)")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def cmd_export(args) -> int:
    with _open_store(Path(args.store)) as store:
        html_path, json_path = export(store, args.run_id, Path(args.reports))
    print(f"wrote {html_path}\nwrote {json_path}")
    return 0


# ---- recording and accuracy (E-05) -------------------------------------------------------------------

def _fixture_pages(fixtures: Path):
    """Unique readable fixture files (by content), with their manifest entries."""
    manifest = yaml.safe_load((fixtures / "manifest.yaml").read_text(encoding="utf-8"))
    seen: dict[str, tuple[Path, dict]] = {}
    for fx in manifest["fixtures"]:
        for entry in fx["documents"]:
            if entry["read_state"] != "readable":
                continue
            path = fixtures / fx["id"] / entry["file"]
            key = hashlib.sha256(path.read_bytes()).hexdigest()
            seen.setdefault(key, (path, entry))
    return manifest, seen


def cmd_record(args) -> int:
    fixtures = Path(args.fixtures)
    rule_set = load_rule_set(args.rules)
    _, pages = _fixture_pages(fixtures)
    client = RecordingClient(OllamaClient(args.model, args.ollama_url, timeout_s=args.timeout))
    info = client.info()
    out = Path(args.out) if args.out else fixtures / "replay" / _replay_name(args.model)
    kept = 0 if args.fresh else client.preload(out)
    print(f"recording {info.model_id} ({info.model_version[:19]}) via ollama {info.runtime_version}: "
          f"{len(pages)} unique fixture pages" + (f", {kept} already recorded in {out} (kept)" if kept else ""))
    schema, prompt = response_schema(rule_set), build_prompt(rule_set, 1)
    failures = 0
    for n, (key, (path, _)) in enumerate(sorted(pages.items(), key=lambda kv: str(kv[1][0])), start=1):
        if key in client.responses:
            continue
        status = ""
        for attempt in (1, 2):  # one retry, as in extraction (A2 7.7)
            try:
                client.generate(key, prompt, [page_png(path, 1)], schema)
                status = "ok" if attempt == 1 else "ok on retry"
                break
            except Exception as exc:  # keep going; a missing answer replays as extraction_failed
                status = f"FAILED: {exc}"
        if status.startswith("FAILED"):
            failures += 1
        print(f"  [{n:3}/{len(pages)}] {path.parent.name}/{path.name}: {status}", flush=True)
        client.save(out)  # save as we go, so an interruption loses nothing
    print(f"saved {len(client.responses)} answers to {out}" + (f" ({failures} failed)" if failures else ""))
    return 0 if not failures else 1


def measure(replay: Path, fixtures: Path, rules: Path) -> dict:
    """Run every fixture through the real pipeline with a replay file and compare with ground truth.

    Two views: (1) extraction accuracy of the candidates the model proposed, before review; (2) the outcomes
    if a reviewer accepted every candidate without checking, the worst case for false-satisfied (E-05).
    """
    manifest = yaml.safe_load((fixtures / "manifest.yaml").read_text(encoding="utf-8"))
    client = ReplayClient(replay)
    totals = {"documents": 0, "type_correct": 0, "dates_expected": 0, "dates_correct": 0, "dates_wrong": 0,
              "dates_missing": 0, "dates_extra": 0, "refused_by_gate": 0, "extraction_failed": 0,
              "outcomes": 0, "outcomes_correct": 0, "false_satisfied": 0}
    per_fixture, errors = [], []
    with tempfile.TemporaryDirectory() as tmp, RunStore(Path(tmp) / "accuracy.sqlite") as store:
        for fx in manifest["fixtures"]:
            req = RunRequest(folder=fixtures / fx["id"], driver_class=fx["driver_class"],
                             medical_variance=fx["medical_variance"], evaluation_date=str(manifest["evaluation_date"]),
                             rule_set_path=rules, driver_ref=fx["id"])
            run_id = register(store, req)
            prepare(store, run_id)
            extract_run(store, run_id, client)
            docs = {d.doc_id: d.filename for d in store.documents(run_id)}
            got: dict[str, dict[str, str]] = {}
            for v in store.values(run_id):
                got.setdefault(docs[v.doc_id], {})[v.field] = v.value
            for u in store.unresolved(run_id):
                totals["extraction_failed" if u.reason == "extraction_failed" else "refused_by_gate"] += 1
            for entry in fx["documents"]:
                if entry["read_state"] != "readable":
                    continue
                g = got.get(entry["file"], {})
                totals["documents"] += 1
                if g.get("document_type") == entry["type"]:
                    totals["type_correct"] += 1
                else:
                    errors.append(f"{fx['id']}/{entry['file']}: type {g.get('document_type')!r}, truth {entry['type']!r}")
                truth = {k: v.isoformat() for k, v in entry["dates"].items()}
                for f, tv in truth.items():
                    totals["dates_expected"] += 1
                    if f not in g:
                        totals["dates_missing"] += 1
                        errors.append(f"{fx['id']}/{entry['file']}: {f} missing, truth {tv}")
                    elif g[f] == tv:
                        totals["dates_correct"] += 1
                    else:
                        totals["dates_wrong"] += 1
                        errors.append(f"{fx['id']}/{entry['file']}: {f} {g[f]}, truth {tv}")
                for f in set(g) - set(truth) - {"document_type"}:
                    totals["dates_extra"] += 1
                    errors.append(f"{fx['id']}/{entry['file']}: extra {f} {g[f]}")
            # worst case: a reviewer accepts every candidate unchecked
            for item in review_queue(store, run_id):
                accept_value(store, run_id, item.item_id, reviewer="accuracy-harness")
            if store.current_state(run_id) is RunState.VALUES_IN_REVIEW:
                evaluate_run(store, run_id)
            findings = {f.rule_id: f.outcome for f in store.findings(run_id) if f.rule_id}
            wrong = []
            for rid, exp in fx["expected"].items():
                totals["outcomes"] += 1
                if findings.get(rid) == exp["outcome"]:
                    totals["outcomes_correct"] += 1
                else:
                    wrong.append(f"{rid}: {findings.get(rid)} (truth {exp['outcome']})")
                    if findings.get(rid) == "satisfied":
                        totals["false_satisfied"] += 1
            per_fixture.append({"fixture": fx["id"], "outcomes_wrong": wrong})
    info = client.info()
    return {"model": {"id": info.model_id, "version": info.model_version, "runtime": info.runtime_version},
            "prompt_version": client.data["prompt_version"], "recorded_at": client.data.get("recorded_at"),
            "totals": totals, "per_fixture": per_fixture, "errors": errors}


def _accuracy_markdown(r: dict) -> str:
    t = r["totals"]
    pct = lambda a, b: f"{100 * a / b:.1f}%" if b else "n/a"  # noqa: E731
    lines = [
        "# Extraction accuracy (evidence E-05)", "",
        f"Model `{r['model']['id']}` ({r['model']['version'][:19]}), {r['model']['runtime'] or ''}, prompt "
        f"`{r['prompt_version']}`, recorded {r['recorded_at']}. Fixture set: `fixtures/manifest.yaml` "
        "(synthetic data only). Pipeline: real intake, real OCR, replayed model answers, the schema & source gate.", "",
        "| Measure | Result |", "|---|---|",
        f"| Document type correct | {t['type_correct']} / {t['documents']} ({pct(t['type_correct'], t['documents'])}) |",
        f"| Governing dates correct | {t['dates_correct']} / {t['dates_expected']} ({pct(t['dates_correct'], t['dates_expected'])}) |",
        f"| Dates wrong / missing / extra | {t['dates_wrong']} / {t['dates_missing']} / {t['dates_extra']} |",
        f"| Answer parts refused by the gate | {t['refused_by_gate']} |",
        f"| Documents with extraction failed | {t['extraction_failed']} |",
        f"| Rule outcomes correct if every candidate were accepted unchecked | {t['outcomes_correct']} / {t['outcomes']} |",
        f"| **False satisfied** (reported satisfied, truth not) under that worst case | **{t['false_satisfied']}** |",
        "",
        "The worst case skips human review on purpose. In the real flow every value is confirmed against its page "
        "before evaluation, and a value the reviewer cannot confirm is rejected, which makes the item unresolved, "
        "never satisfied.", "",
    ]
    if r["errors"]:
        lines += ["## Extraction differences from ground truth", ""] + [f"- {e}" for e in r["errors"]] + [""]
    wrong = [f for f in r["per_fixture"] if f["outcomes_wrong"]]
    if wrong:
        lines += ["## Outcome differences under the worst case", ""]
        lines += [f"- {f['fixture']}: {'; '.join(f['outcomes_wrong'])}" for f in wrong] + [""]
    return "\n".join(lines)


def cmd_accuracy(args) -> int:
    result = measure(Path(args.replay), Path(args.fixtures), Path(args.rules))
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.with_suffix(".json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8", newline="\n")
    out.with_suffix(".md").write_text(_accuracy_markdown(result), encoding="utf-8", newline="\n")
    t = result["totals"]
    print(f"type {t['type_correct']}/{t['documents']}, dates {t['dates_correct']}/{t['dates_expected']}, "
          f"false satisfied {t['false_satisfied']}\nwrote {out.with_suffix('.md')} and {out.with_suffix('.json')}")
    return 0


# ---- argument parsing ----------------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="dfa", description="Driver Qualification File Audit Assistant")
    p.add_argument("--store", default=str(DEFAULT_STORE), help="run store (SQLite) path")
    sub = p.add_subparsers(dest="command", required=True)

    def model_args(sp, required=True):
        g = sp.add_mutually_exclusive_group(required=required)
        g.add_argument("--replay", help="replay file of recorded model answers")
        g.add_argument("--model", help="Ollama model tag, e.g. qwen3-vl:8b-instruct")
        sp.add_argument("--ollama-url", default=DEFAULT_URL)
        sp.add_argument("--timeout", type=float, default=180.0, help="seconds per model answer")

    r = sub.add_parser("run", help="register, prepare, and extract one driver folder")
    r.add_argument("folder")
    r.add_argument("--class", dest="driver_class", choices=["cdl", "non_cdl"], required=True)
    r.add_argument("--variance", action="store_true", help="the driver holds a medical variance")
    r.add_argument("--date", default=date.today().isoformat(), help="evaluation date YYYY-MM-DD (default today)")
    r.add_argument("--driver-ref", help="driver reference (default: folder name)")
    r.add_argument("--rules", default=str(DEFAULT_RULES))
    model_args(r)
    r.set_defaults(func=cmd_run)

    s = sub.add_parser("resume", help="resume a halted run and carry on")
    s.add_argument("run_id")
    model_args(s)
    s.set_defaults(func=cmd_resume)

    s = sub.add_parser("status", help="show a run")
    s.add_argument("run_id")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("review", help="open the review workbench")
    s.add_argument("run_id")
    s.add_argument("--reviewer", required=True)
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--reports", default=str(DEFAULT_REPORTS))
    s.add_argument("--no-browser", action="store_true")
    s.set_defaults(func=cmd_review)

    s = sub.add_parser("export", help="export the reviewed report")
    s.add_argument("run_id")
    s.add_argument("--reports", default=str(DEFAULT_REPORTS))
    s.set_defaults(func=cmd_export)

    s = sub.add_parser("record", help="record the local model's answers for every fixture page")
    s.add_argument("--model", required=True)
    s.add_argument("--ollama-url", default=DEFAULT_URL)
    s.add_argument("--timeout", type=float, default=180.0)
    s.add_argument("--fixtures", default=str(DEFAULT_FIXTURES))
    s.add_argument("--rules", default=str(DEFAULT_RULES))
    s.add_argument("--out", help="replay file (default fixtures/replay/<model>.json)")
    s.add_argument("--fresh", action="store_true", help="ignore answers already in the replay file")
    s.set_defaults(func=cmd_record)

    s = sub.add_parser("accuracy", help="measure a replay file against the fixture ground truth")
    s.add_argument("--replay", required=True)
    s.add_argument("--fixtures", default=str(DEFAULT_FIXTURES))
    s.add_argument("--rules", default=str(DEFAULT_RULES))
    s.add_argument("--out", default="docs/evidence/accuracy", help="output path without extension")
    s.set_defaults(func=cmd_accuracy)
    return p


EXPECTED = (RequestError, PreparationHalted, ExtractionHalted, OcrUnavailable, ModelUnavailable, ExportRefused,
            TransitionError, StoreError, ValueError)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except EXPECTED as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
