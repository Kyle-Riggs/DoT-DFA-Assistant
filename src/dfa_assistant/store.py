"""Run Record Store: one SQLite file per carrier, append-only (A2 7.9).

This module owns the database file and the run lifecycle. Each state move is
validated by ``dfa_assistant.states`` and written as a new log row, so a run's
history can be read back exactly and a failed run resumes rather than restarts
(NFR-15). Later components add documents, values, findings, and review actions
through their own methods on this class.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Callable

from .states import HaltReason, RunState, TransitionError, check_forward, check_halt, resume_target

SCHEMA_VERSION = 1


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StoreError(RuntimeError):
    """Raised for a store that cannot be opened or a run that does not exist."""


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    driver_ref: str
    driver_class: str
    medical_variance: bool
    evaluation_date: str
    folder_path: str
    rule_set_path: str
    model_id: str | None
    model_version: str | None
    prompt_version: str | None
    created_at: str


@dataclass(frozen=True)
class RuleSetPin:
    rule_set_id: str
    rule_set_version: str
    rule_set_sha256: str
    pinned_at: str


@dataclass(frozen=True)
class DocumentRecord:
    doc_id: str
    filename: str
    file_type: str
    size_bytes: int
    sha256: str
    read_state: str  # readable | unreadable
    read_reason: str | None
    page_count: int | None


@dataclass(frozen=True)
class ValueRecord:
    """A candidate value (A2 7.3). field is "document_type" or a declared date field."""
    value_id: str
    doc_id: str
    page: int
    field: str
    value: str
    origin: str  # model | reviewer
    model_id: str | None
    status: str  # candidate | accepted | corrected | rejected
    flags: str | None
    round: int
    replaces: str | None = None


@dataclass(frozen=True)
class FindingRecord:
    finding_id: str
    round: int
    rule_id: str | None
    doc_id: str | None
    citation: str
    outcome: str
    severity: str | None
    statement: str
    action_required: str | None
    anchors: list = field(default_factory=list)  # list of dicts: doc_id, filename, page, field
    status: str = "candidate"
    governing_doc: str | None = None
    superseded: list = field(default_factory=list)
    linked: list = field(default_factory=list)


@dataclass(frozen=True)
class UnresolvedEntry:
    """Something the system could not substantiate (A2 7.3); reported in the unresolved set."""
    entry_id: str
    doc_id: str | None
    reason: str  # unclassified | extraction_failed | schema_failure | no_page_reference | value_rejected
    affected_item: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ItemLink:
    rule_id: str
    doc_id: str
    reviewer: str
    reason: str | None
    at: str


@dataclass(frozen=True)
class PageRecord:
    doc_id: str
    page: int
    words: int
    good_words: int
    mean_conf: float | None
    usable: bool
    error: str | None = None


@dataclass(frozen=True)
class PreparationRecord:
    ocr_engine: str
    ocr_version: str
    settings: dict
    prepared_at: str


@dataclass(frozen=True)
class ExtractionRecord:
    model_id: str
    model_version: str
    mode: str
    runtime: str | None
    prompt_version: str
    extracted_at: str


@dataclass(frozen=True)
class ReviewAction:
    """One entry of the append-only review log (A2 7.3, NFR-06)."""
    item_kind: str  # value | finding
    item_id: str
    action: str  # accept | correct | reject
    prior_value: str | None
    new_value: str | None
    reason: str | None
    reviewer: str


@dataclass(frozen=True)
class ReviewChange:
    """Everything one reviewer action changes, committed together (A2 I-11)."""
    action: ReviewAction | None = None
    value_status: tuple[str, str] | None = None  # (value_id, new status)
    finding_update: tuple[str, str, str | None, str | None] | None = None  # (finding_id, status, severity, action)
    new_value: ValueRecord | None = None
    unresolved: UnresolvedEntry | None = None
    link: tuple[str, str, str | None] | None = None  # (rule_id, doc_id, reason)
    reviewer: str | None = None  # for a link, which has no action row
    return_to_values: bool = False  # PR-18: a changed value after evaluation sends the run back


@dataclass(frozen=True)
class StateEntry:
    seq: int
    state: RunState
    halt_reason: HaltReason | None
    detail: str | None
    at: str


class RunStore:
    def __init__(self, path: str | Path, *, clock: Callable[[], str] = _utc_now,
                 new_id: Callable[[], str] = lambda: uuid.uuid4().hex):
        self.path = Path(path)
        self._clock = clock
        self._new_id = new_id
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        if version == 0:
            script = resources.files("dfa_assistant").joinpath("schemas/run_store.sql").read_text(encoding="utf-8")
            with self.conn:
                self.conn.executescript(script)
                self.conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        elif version != SCHEMA_VERSION:
            self.conn.close()
            raise StoreError(f"{self.path}: unsupported store schema version {version}")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "RunStore":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ---- runs -------------------------------------------------------------

    def create_run(self, *, driver_ref: str, driver_class: str, medical_variance: bool,
                   evaluation_date: str, folder_path: str, rule_set_path: str,
                   model_id: str | None = None, model_version: str | None = None,
                   prompt_version: str | None = None) -> str:
        """Insert a run record. The run has no state until registration completes."""
        run_id = self._new_id()
        with self.conn:
            self.conn.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, driver_ref, driver_class, int(medical_variance), evaluation_date, folder_path,
                 rule_set_path, model_id, model_version, prompt_version, self._clock()),
            )
        return run_id

    def get_run(self, run_id: str) -> RunRecord:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise StoreError(f"no run {run_id}")
        data = dict(row)
        data["medical_variance"] = bool(data["medical_variance"])
        return RunRecord(**data)

    # ---- rule-set pin --------------------------------------------------------

    def pin_rule_set(self, run_id: str, *, rule_set_id: str, rule_set_version: str, rule_set_sha256: str) -> None:
        """Record the validated rule set this run uses. A run is pinned once (PR-03)."""
        self.get_run(run_id)
        try:
            with self.conn:
                self.conn.execute("INSERT INTO rule_set_pins VALUES (?,?,?,?,?)",
                                  (run_id, rule_set_id, rule_set_version, rule_set_sha256, self._clock()))
        except sqlite3.IntegrityError as exc:
            raise StoreError(f"run {run_id} already has a pinned rule set") from exc

    def rule_set_pin(self, run_id: str) -> RuleSetPin | None:
        self.get_run(run_id)
        row = self.conn.execute(
            "SELECT rule_set_id, rule_set_version, rule_set_sha256, pinned_at FROM rule_set_pins WHERE run_id = ?",
            (run_id,)).fetchone()
        return RuleSetPin(**dict(row)) if row else None

    # ---- documents ----------------------------------------------------------

    def add_documents(self, run_id: str, docs: list[DocumentRecord]) -> None:
        """Insert a run's document records in one transaction: all or none."""
        self.get_run(run_id)
        at = self._clock()
        with self.conn:
            self.conn.executemany(
                "INSERT INTO documents VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(d.doc_id, run_id, d.filename, d.file_type, d.size_bytes, d.sha256, d.read_state,
                  d.read_reason, d.page_count, at) for d in docs],
            )

    def documents(self, run_id: str) -> list[DocumentRecord]:
        self.get_run(run_id)
        rows = self.conn.execute(
            "SELECT doc_id, filename, file_type, size_bytes, sha256, read_state, read_reason, page_count "
            "FROM documents WHERE run_id = ? ORDER BY doc_id", (run_id,)).fetchall()
        return [DocumentRecord(**dict(r)) for r in rows]

    def mark_unreadable(self, doc_id: str, reason: str) -> None:
        """Downgrade a readable document to unreadable (Preparation found no usable text)."""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE documents SET read_state = 'unreadable', read_reason = ?, page_count = NULL WHERE doc_id = ?",
                (reason, doc_id))
        if cur.rowcount != 1:
            raise StoreError(f"no document {doc_id}")

    # ---- preparation ------------------------------------------------------------

    def record_preparation(self, run_id: str, *, ocr_engine: str, ocr_version: str, settings: dict,
                           pages: list[PageRecord], unreadable: dict[str, str]) -> None:
        """Store page anchors, downgrade documents with no usable text, and enter Prepared: one transaction."""
        check_forward(self.current_state(run_id), RunState.PREPARED)
        if self.rule_set_pin(run_id) is None:
            raise StoreError(f"run {run_id} cannot be prepared without a pinned rule set")
        at = self._clock()
        c = self.conn
        with c:
            c.execute("INSERT INTO preparations VALUES (?,?,?,?,?)",
                      (run_id, ocr_engine, ocr_version, json.dumps(settings, sort_keys=True), at))
            c.executemany("INSERT INTO pages VALUES (?,?,?,?,?,?,?)",
                          [(p.doc_id, p.page, p.words, p.good_words, p.mean_conf, int(p.usable), p.error)
                           for p in pages])
            for doc_id, reason in sorted(unreadable.items()):
                c.execute("UPDATE documents SET read_state = 'unreadable', read_reason = ?, page_count = NULL "
                          "WHERE doc_id = ? AND run_id = ?", (reason, doc_id, run_id))
            c.execute("INSERT INTO run_state_log (run_id, state, halt_reason, detail, at) VALUES (?,?,?,?,?)",
                      (run_id, RunState.PREPARED.value, None,
                       f"{len(pages)} page(s) anchored; {len(unreadable)} document(s) without usable text", at))

    def preparation(self, run_id: str) -> PreparationRecord | None:
        self.get_run(run_id)
        row = self.conn.execute("SELECT ocr_engine, ocr_version, settings, prepared_at FROM preparations "
                                "WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["settings"] = json.loads(d["settings"])
        return PreparationRecord(**d)

    def pages(self, run_id: str) -> list[PageRecord]:
        self.get_run(run_id)
        rows = self.conn.execute(
            "SELECT p.doc_id, p.page, p.words, p.good_words, p.mean_conf, p.usable, p.error FROM pages p "
            "JOIN documents d ON d.doc_id = p.doc_id WHERE d.run_id = ? ORDER BY p.doc_id, p.page", (run_id,)).fetchall()
        return [PageRecord(r["doc_id"], r["page"], r["words"], r["good_words"], r["mean_conf"], bool(r["usable"]),
                           r["error"]) for r in rows]

    # ---- extraction ---------------------------------------------------------------

    def record_extraction(self, run_id: str, *, model_id: str, model_version: str, mode: str, runtime: str | None,
                          prompt_version: str, values: list[ValueRecord], unresolved: list[UnresolvedEntry]) -> None:
        """Store all candidates and unresolved entries and enter Values in review: one transaction."""
        check_forward(self.current_state(run_id), RunState.VALUES_IN_REVIEW)
        at = self._clock()
        c = self.conn
        with c:
            c.execute("INSERT INTO extractions VALUES (?,?,?,?,?,?,?)",
                      (run_id, model_id, model_version, mode, runtime, prompt_version, at))
            c.executemany("INSERT INTO candidate_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          [(v.value_id, run_id, v.doc_id, v.page, v.field, v.value, v.origin, v.model_id, v.status,
                            v.flags, v.round, v.replaces) for v in values])
            c.executemany("INSERT INTO unresolved_entries VALUES (?,?,?,?,?,?)",
                          [(e.entry_id, run_id, e.doc_id, e.reason, e.affected_item, e.detail) for e in unresolved])
            c.execute("INSERT INTO run_state_log (run_id, state, halt_reason, detail, at) VALUES (?,?,?,?,?)",
                      (run_id, RunState.VALUES_IN_REVIEW.value, None,
                       f"{len(values)} candidate value(s), {len(unresolved)} unresolved ({mode} {model_id})", at))

    def extraction(self, run_id: str) -> ExtractionRecord | None:
        self.get_run(run_id)
        row = self.conn.execute("SELECT model_id, model_version, mode, runtime, prompt_version, extracted_at "
                                "FROM extractions WHERE run_id = ?", (run_id,)).fetchone()
        return ExtractionRecord(**dict(row)) if row else None

    # ---- values ---------------------------------------------------------------

    def add_values(self, run_id: str, values: list[ValueRecord]) -> None:
        self.get_run(run_id)
        with self.conn:
            self.conn.executemany(
                "INSERT INTO candidate_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(v.value_id, run_id, v.doc_id, v.page, v.field, v.value, v.origin, v.model_id, v.status,
                  v.flags, v.round, v.replaces) for v in values])

    def values(self, run_id: str) -> list[ValueRecord]:
        self.get_run(run_id)
        rows = self.conn.execute(
            "SELECT value_id, doc_id, page, field, value, origin, model_id, status, flags, round, replaces "
            "FROM candidate_values WHERE run_id = ? ORDER BY value_id", (run_id,)).fetchall()
        return [ValueRecord(**dict(r)) for r in rows]

    # ---- unresolved entries -------------------------------------------------------

    def add_unresolved(self, run_id: str, entries: list[UnresolvedEntry]) -> None:
        self.get_run(run_id)
        with self.conn:
            self.conn.executemany("INSERT INTO unresolved_entries VALUES (?,?,?,?,?,?)",
                                  [(e.entry_id, run_id, e.doc_id, e.reason, e.affected_item, e.detail) for e in entries])

    def unresolved(self, run_id: str) -> list[UnresolvedEntry]:
        self.get_run(run_id)
        rows = self.conn.execute("SELECT entry_id, doc_id, reason, affected_item, detail FROM unresolved_entries "
                                 "WHERE run_id = ? ORDER BY entry_id", (run_id,)).fetchall()
        return [UnresolvedEntry(**dict(r)) for r in rows]

    # ---- review actions -------------------------------------------------------------

    def commit_review(self, run_id: str, change: ReviewChange) -> None:
        """Apply one reviewer action and its log entry in a single transaction: all or nothing.

        The caller (the review service) decides what the action changes; this
        method only guarantees that the changes and the log entry commit together.
        """
        if change.return_to_values:
            check_forward(self.current_state(run_id), RunState.VALUES_IN_REVIEW)
        at = self._clock()
        c = self.conn
        with c:
            if change.action:
                a = change.action
                c.execute("INSERT INTO review_actions (run_id, item_kind, item_id, action, prior_value, new_value, "
                          "reason, reviewer, at) VALUES (?,?,?,?,?,?,?,?,?)",
                          (run_id, a.item_kind, a.item_id, a.action, a.prior_value, a.new_value, a.reason,
                           a.reviewer, at))
            if change.value_status:
                value_id, status = change.value_status
                if c.execute("UPDATE candidate_values SET status = ? WHERE value_id = ? AND run_id = ?",
                             (status, value_id, run_id)).rowcount != 1:
                    raise StoreError(f"no value {value_id} in run {run_id}")
            if change.finding_update:
                finding_id, status, severity, action_text = change.finding_update
                if c.execute("UPDATE findings SET status = ?, severity = ?, action_required = ? "
                             "WHERE finding_id = ? AND run_id = ?",
                             (status, severity, action_text, finding_id, run_id)).rowcount != 1:
                    raise StoreError(f"no finding {finding_id} in run {run_id}")
            if change.new_value:
                v = change.new_value
                c.execute("INSERT INTO candidate_values VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                          (v.value_id, run_id, v.doc_id, v.page, v.field, v.value, v.origin, v.model_id, v.status,
                           v.flags, v.round, v.replaces))
            if change.unresolved:
                e = change.unresolved
                c.execute("INSERT INTO unresolved_entries VALUES (?,?,?,?,?,?)",
                          (e.entry_id, run_id, e.doc_id, e.reason, e.affected_item, e.detail))
            if change.link:
                rule_id, doc_id, reason = change.link
                c.execute("INSERT INTO item_links (run_id, rule_id, doc_id, reviewer, reason, at) VALUES (?,?,?,?,?,?)",
                          (run_id, rule_id, doc_id, change.reviewer, reason, at))
            if change.return_to_values:
                c.execute("INSERT INTO run_state_log (run_id, state, halt_reason, detail, at) VALUES (?,?,?,?,?)",
                          (run_id, RunState.VALUES_IN_REVIEW.value, None, "returned for re-evaluation", at))

    def review_log(self, run_id: str) -> list[dict]:
        self.get_run(run_id)
        return [dict(r) for r in self.conn.execute(
            "SELECT action_id, item_kind, item_id, action, prior_value, new_value, reason, reviewer, at "
            "FROM review_actions WHERE run_id = ? ORDER BY action_id", (run_id,))]

    # ---- review action counts ------------------------------------------------------------

    def review_action_counts(self, run_id: str) -> dict[str, dict[str, int]]:
        """Counts of accept / correct / reject actions, per item kind (value, finding)."""
        self.get_run(run_id)
        counts = {kind: {"accept": 0, "correct": 0, "reject": 0} for kind in ("value", "finding")}
        for r in self.conn.execute("SELECT item_kind, action, COUNT(*) FROM review_actions WHERE run_id = ? "
                                   "GROUP BY item_kind, action", (run_id,)):
            counts[r[0]][r[1]] = r[2]
        return counts

    # ---- links -----------------------------------------------------------------

    def add_link(self, run_id: str, *, rule_id: str, doc_id: str, reviewer: str, reason: str | None = None) -> None:
        self.get_run(run_id)
        with self.conn:
            self.conn.execute("INSERT INTO item_links (run_id, rule_id, doc_id, reviewer, reason, at) VALUES (?,?,?,?,?,?)",
                              (run_id, rule_id, doc_id, reviewer, reason, self._clock()))

    def links(self, run_id: str) -> list[ItemLink]:
        self.get_run(run_id)
        rows = self.conn.execute("SELECT rule_id, doc_id, reviewer, reason, at FROM item_links WHERE run_id = ? "
                                 "ORDER BY link_id", (run_id,)).fetchall()
        return [ItemLink(**dict(r)) for r in rows]

    # ---- evaluation rounds and findings ----------------------------------------------

    def record_evaluation(self, run_id: str, findings: list[FindingRecord], unmatched: list[str]) -> int:
        """Enter Findings in review and store the round's findings, all in one transaction."""
        check_forward(self.current_state(run_id), RunState.FINDINGS_IN_REVIEW)
        rnd = self.current_round(run_id) + 1
        if any(f.round != rnd for f in findings):
            raise StoreError(f"findings must belong to round {rnd}")
        at = self._clock()
        with self.conn:
            self.conn.execute("INSERT INTO run_state_log (run_id, state, halt_reason, detail, at) VALUES (?,?,?,?,?)",
                              (run_id, RunState.FINDINGS_IN_REVIEW.value, None, f"round {rnd}", at))
            self.conn.execute("INSERT INTO evaluation_rounds VALUES (?,?,?,?)",
                              (run_id, rnd, json.dumps(unmatched), at))
            self.conn.executemany(
                "INSERT INTO findings (finding_id, run_id, round, rule_id, doc_id, citation, outcome, severity, "
                "statement, action_required, anchors, status, governing_doc, superseded, linked) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(f.finding_id, run_id, f.round, f.rule_id, f.doc_id, f.citation, f.outcome, f.severity,
                  f.statement, f.action_required, json.dumps(f.anchors), f.status, f.governing_doc,
                  json.dumps(f.superseded), json.dumps(f.linked)) for f in findings])
        return rnd

    def findings(self, run_id: str, round: int | None = None) -> list[FindingRecord]:
        """Findings of one round; by default the live (latest) round. Earlier rounds stay stored."""
        rnd = self.current_round(run_id) if round is None else round
        rows = self.conn.execute(
            "SELECT finding_id, round, rule_id, doc_id, citation, outcome, severity, statement, action_required, "
            "anchors, status, governing_doc, superseded, linked FROM findings WHERE run_id = ? AND round = ? "
            "ORDER BY rowid", (run_id, rnd)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            for key in ("anchors", "superseded", "linked"):
                d[key] = json.loads(d[key])
            out.append(FindingRecord(**d))
        return out

    def unmatched(self, run_id: str, round: int | None = None) -> list[str]:
        rnd = self.current_round(run_id) if round is None else round
        row = self.conn.execute("SELECT unmatched FROM evaluation_rounds WHERE run_id = ? AND round = ?",
                                (run_id, rnd)).fetchone()
        return json.loads(row[0]) if row else []

    # ---- state ------------------------------------------------------------

    def state_history(self, run_id: str) -> list[StateEntry]:
        self.get_run(run_id)
        rows = self.conn.execute(
            "SELECT seq, state, halt_reason, detail, at FROM run_state_log WHERE run_id = ? ORDER BY seq",
            (run_id,),
        ).fetchall()
        return [
            StateEntry(r["seq"], RunState(r["state"]), HaltReason(r["halt_reason"]) if r["halt_reason"] else None,
                       r["detail"], r["at"])
            for r in rows
        ]

    def current_state(self, run_id: str) -> RunState | None:
        history = self.state_history(run_id)
        return history[-1].state if history else None

    def current_round(self, run_id: str) -> int:
        """Evaluation round: the number of times the run has entered Findings in review."""
        self.get_run(run_id)
        return self.conn.execute(
            "SELECT COUNT(*) FROM run_state_log WHERE run_id = ? AND state = ?",
            (run_id, RunState.FINDINGS_IN_REVIEW.value),
        ).fetchone()[0]

    def advance(self, run_id: str, target: RunState, detail: str | None = None) -> None:
        check_forward(self.current_state(run_id), target)
        self._log(run_id, target, None, detail)

    def halt(self, run_id: str, reason: HaltReason, detail: str | None = None) -> None:
        check_halt(self.current_state(run_id))
        self._log(run_id, RunState.HALTED, reason, detail)

    def resume(self, run_id: str) -> RunState:
        """Return a halted run to its last completed state, unless the halt voided it."""
        history = self.state_history(run_id)
        if not history or history[-1].state is not RunState.HALTED:
            raise TransitionError("only a halted run can resume")
        target = resume_target(history[-2].state, history[-1].halt_reason)
        self._log(run_id, target, None, "resumed")
        return target

    def _log(self, run_id: str, state: RunState, reason: HaltReason | None, detail: str | None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO run_state_log (run_id, state, halt_reason, detail, at) VALUES (?,?,?,?,?)",
                (run_id, state.value, reason.value if reason else None, detail, self._clock()),
            )
