"""Run Record Store: one SQLite file per carrier, append-only (A2 7.9).

This module owns the database file and the run lifecycle. Each state move is
validated by ``dfa_assistant.states`` and written as a new log row, so a run's
history can be read back exactly and a failed run resumes rather than restarts
(NFR-15). Later components add documents, values, findings, and review actions
through their own methods on this class.
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass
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
    rule_set_id: str
    rule_set_version: str
    model_id: str | None
    model_version: str | None
    prompt_version: str | None
    created_at: str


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
                   evaluation_date: str, folder_path: str, rule_set_id: str, rule_set_version: str,
                   model_id: str | None = None, model_version: str | None = None,
                   prompt_version: str | None = None) -> str:
        """Insert a run record. The run has no state until registration completes."""
        run_id = self._new_id()
        with self.conn:
            self.conn.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, driver_ref, driver_class, int(medical_variance), evaluation_date, folder_path,
                 rule_set_id, rule_set_version, model_id, model_version, prompt_version, self._clock()),
            )
        return run_id

    def get_run(self, run_id: str) -> RunRecord:
        row = self.conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if row is None:
            raise StoreError(f"no run {run_id}")
        data = dict(row)
        data["medical_variance"] = bool(data["medical_variance"])
        return RunRecord(**data)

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
