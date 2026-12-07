# Requirements traceability: what was built and what proves it

Each requirement from the Assignment 2 design, its status in the prototype, and the test or artifact that settles it. Test names are in `tests/`; E-01, E-03, and E-05 are described in the README's Testing section; "case A–G" refers to the README's walkthrough table (Running it).

The requirements baseline is unchanged since the Assignment 2 design phase: 23 functional requirements (FR) and 16 non-functional requirements (NFR). The tables show what was built against each one and the test that settles it. *Status*: **Met** means implemented and verified by the named evidence. **Partial** means implemented, with evidence weaker than the requirement asks. **Not built** means out of scope for the prototype.

**Functional requirements**

| ID | Requirement (short form) | Pri. | Status | Evidence (test or artifact) |
|---|---|---|---|---|
| FR-01 | Register every file with id and metadata | Must | Met | `test_intake`: one record per file on all 15 fixtures |
| FR-02 | Candidate type from the § 391.51(b) list, or *unclassified* | Must | Met | E-05: 99/99 types; `test_gate` unclassified cases |
| FR-03 | Extract governing dates as candidates | Must | Met | E-05: 62/63 dates; `test_extraction` provenance |
| FR-04 | Unreadable is distinct from missing | Must | Met | `test_evaluation`: one *unreadable* finding per bad file; SC-03 |
| FR-05 | Rules come from an editable, versioned rule set | Must | Met | `test_removing_a_rule_from_the_rule_set_removes_only_its_finding` |
| FR-06 | Rules qualified by driver class | Must | Met | Manifest check: expected items are exactly the applicable rules |
| FR-07 | Report names the rule-set id and version | Should | Met | `test_run_record_names_rule_set_model_and_ground_truth_origin` (also sha256) |
| FR-08 | Detect absent required types | Must | Met | All fixture outcomes match ground truth |
| FR-09 | Currency by interval, not calendar year | Must | Met | `bnd-annual-11mo/12mo/13mo` and expires-on-the-day fixtures |
| FR-10 | Severity: recordkeeping vs disqualifying | Must | Met | Ground-truth severities; escalation tests |
| FR-11 | Every finding cites a subsection | Must | Met | `test_every_rule_cites_a_subsection`, `test_findings_carry_rule_citation_and_source_anchors` |
| FR-12 | Every finding traceable to document and page, otherwise unresolved | Must | Met | `test_every_presented_finding_is_traceable`; gate refusals become unresolved entries |
| FR-13 | Candidates never presented or exported as established | Must | Met | `test_open_candidate_blocks_evaluation`, `test_export_refused_while_findings_are_candidates` |
| FR-14 | Accept, correct, or reject each item, and record it | Must | Met | `test_correction_keeps_the_original_and_logs_both_values`, `test_an_accepted_value_can_be_changed_after_evaluation`; walkthrough cases C and C2 |
| FR-15 | Report from reviewed findings, by severity; rejected excluded | Must | Met | `test_rejected_findings_are_left_out_and_counted`; case B |
| FR-16 | Disqualifying findings as a separate escalation set | Must | Met | `test_escalation_comes_first_names_the_driver_and_matches_ground_truth`; case A |
| FR-17 | No transmission; sources unmodified | Must | Partial | Loopback-only and source-checksum tests; no network monitor was run |
| FR-18 | Multi-driver roster summary | Should | Not built | One driver per run |
| FR-19 | Run-to-run comparison | Could | Not built | Rounds within one run are kept, but runs are not compared |
| FR-20 | Never satisfied without a validated document | Must | Met | E-05: **0 false satisfied**; rejected date → unresolved tests |
| FR-21 | Class and variance from the reviewer, never inferred | Must | Met | `test_run_record_takes_class_variance_and_driver_ref_from_the_request`; prompt test; `cls-*` fixtures |
| FR-22 | Unreadable file never satisfies, even when linked | Must | Met | `test_reviewer_link_makes_the_item_unresolved_never_satisfied`; cases B and E |
| FR-23 | Governing document by rule; others superseded | Must | Met | `sup-expired-and-current-medical`; `test_satisfied_items_and_superseded_documents_are_listed` |

**Non-functional requirements**

| ID | Requirement (short form) | Status | Evidence |
|---|---|---|---|
| NFR-01 | Synthetic data only | Met | Every fixture page is stamped synthetic; generator in `tools/` |
| NFR-02 | Store only type and governing dates | Met | Gate refuses undeclared fields (4 such refusals in E-05); OCR text not stored |
| NFR-03 | No secrets in the repository | Met | gitleaks over full history on every push (CI) |
| NFR-04 | 100% traceability | Met | Traceability test across every fixture report |
| NFR-05 | One status per item | Met | Store schema constraints and triggers; `test_value_status_may_change_but_value_may_not` |
| NFR-06 | Complete action record | Met | `review_log`; reason and reviewer required (`test_reason_and_reviewer_are_required`) |
| NFR-07 | Plain-language statement with adjacent citation | Met | Fixed templates; `test_statements_for_the_mixed_deficiency_folder` |
| NFR-08 | At most one finding per required type | Met | Ground-truth check lists exactly one finding per applicable rule |
| NFR-09 | One folder in under 5 minutes | Met | Largest fixture (8 files), `dfa run` end to end: **15.5 s live** model, **3.1 s replay** (timed run); about 25–30 live runs during development, none over 20 s |
| NFR-10 | Reviewer action under 2 seconds | Partial | Observed immediate in the walkthrough; not measured |
| NFR-11 | No model in evaluation, severity, or qualification | Met | `test_no_model_code_is_reachable_from_rule_evaluation_or_review` (import audit) |
| NFR-12 | Identical findings on repeat | Met | E-03: 20 repeat runs identical, in memory and through the store |
| NFR-13 | Model id and version on every candidate | Met | `test_values_are_candidates_with_model_provenance` (`model@digest`) |
| NFR-14 | Re-run fixtures before any model or prompt change | Met | `docs/evidence/accuracy.md` records model digest and prompt version; replay refuses another prompt version |
| NFR-15 | A bad file does not stop the run | Met | `test_bad_files_are_registered_unreadable_and_the_run_continues`; case E |
| NFR-16 | No model use beyond the approved list | Met | Same import audit; the schema offers only types and declared dates |
