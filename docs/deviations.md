# Interpretations and deviations from the Assignment 2 design

The prototype follows the Assignment 2 (A2) solution design. Where the design was silent, ambiguous, or had to change during the build, the choice made is recorded here. Requirement and processing-rule IDs (FR-, NFR-, PR-) refer to A2.

## Scope

| # | Item | Choice |
|---|---|---|
| 1 | FR-18 roster summary, FR-19 run comparison | Not built (Should / Could). One driver per run. |
| 2 | Fixture formats | Single-page PNG images. Multi-page and encrypted documents are deferred. |
| 3 | PDFs | Registered as *unreadable / unsupported_type*. Encrypted PDFs are detected (`/Encrypt`). |
| 4 | Subfolders and OS junk files | Registered too (relative path as filename), because A2 says no file is ever omitted. |

## Rule set and evaluation

| # | Item | Choice |
|---|---|---|
| 5 | Document-type vocabulary | Added to the rule set (A2 did not list it). "Road test certificate or equivalent" and "variance/SPE certificate" are single types. |
| 6 | Rules with no selection (RS-01, 03, 08, 09) | Any matching document satisfies. RS-02 picks the *earliest* MVR by inquiry date, RS-04 the *latest*. |
| 7 | "Superseded" on both MVR items | Correct by design: with two MVRs, RS-02 governs on the earlier and lists the later as superseded, RS-04 the reverse. |
| 8 | Ties on the selection date, and rules with no selection | The governing document is chosen by filename; the others are superseded. |
| 9 | RS-07 with an MVR that has no medical-certification date | The document does not qualify, so the item is *missing* (fixture `cls-noncdl-entered-as-cdl`). |
| 10 | Rejected required date | The item is *unresolved*. A date never proposed means the document does not qualify (*missing*). |
| 11 | Order of PR-12 outcomes | Applied literally: a reviewer link or a rejected date makes an item *unresolved* only when no validated qualifying document exists. It never overrides *satisfied* or *out of date*. |
| 12 | Findings for satisfied items | Emitted for every applicable rule, so the reviewer and the report see the whole file. |
| 13 | Statement template | `<Required item>: <condition (file)>. Action: <action> [49 CFR <citation>]`. Disqualifying actions start "Do not dispatch the driver until …". |
| 14 | Unreadable file linked to an item | The item is *unresolved* and the file keeps its own *unreadable* finding (FR-22 requires both). Each names the other. One link per file; links cannot be removed in v1. |
| 15 | Rule set changes | A rule set version is never edited in place. A pinned rule set whose sha256 changes is refused. |

## Review

| # | Item | Choice |
|---|---|---|
| 16 | PR-08 "accepted or corrected values" | A correction stores a new value row with status *accepted* (origin reviewer); the original becomes *corrected* and is not used by evaluation. |
| 17 | Rejecting a value after evaluation | Treated like a correction: back to value review, re-evaluate, new round. A2 named only correction. |
| 18 | End of review | Explicit *Finish review*, so a reviewer can still change a finding decision first. Finish is refused while any finding is a candidate. Every change is logged. |
| 19 | Correcting a satisfied finding | Refused (there is no severity or action to change). Correct or reject the underlying value instead. |
| 20 | Driver identity | The driver is shown by folder name only. No name, license number, or birth date is extracted or stored (NFR-02). |
| 21 | Review summary | Counts reviewer actions across all rounds. |

## Store, preparation, extraction

| # | Item | Choice |
|---|---|---|
| 22 | Append-only store | Enforced with SQLite triggers. Only status, severity, and action columns can change; a finding's outcome and citation cannot (PR-17). |
| 23 | Voiding halts | A registration count mismatch voids the run, like a checksum change. A file added or removed before preparation is a registration mismatch; a changed file is a checksum change. |
| 24 | Document record changes | A document can be downgraded readable → unreadable (OCR found no text), never the reverse. |
| 25 | OCR text | Not stored. Only per-page statistics are kept (word count, confident words, mean confidence). Extraction reads the page image. |
| 26 | OCR engine | Tesseract is called directly as a program (stdin/stdout, no temp files) instead of through pytesseract. Its version is recorded per run. |
| 27 | Missing OCR engine | Not a halt reason (A2 lists none). Preparation refuses and the run stays *Registered* until Tesseract is installed. |
| 28 | OCR usability threshold | A page is usable with at least 5 words at confidence 60 or more. Calibration on the fixtures: illegible page 0, worst legible degraded scan 26, median 57 (same under Tesseract 4.1.1 and 5.3.4). Only one illegible fixture exists. |
| 29 | Prompt | Carries plain-language descriptions of each date field, versioned with the prompt (`p1`), not added to the immutable rule set. It never mentions rules, class, or severity. |
| 30 | *Unclassified* answers | Admitted as a candidate type the reviewer can correct; any dates with it are refused. If it stays unclassified, the document is listed as unmatched. |
| 31 | Gate | Never repairs. A field given twice in one answer admits neither. An undeclared field is refused and the rest of the answer is kept; an unoffered type or bad page refuses the whole answer. |
| 32 | Replay mode | Recorded answers are keyed by the page file's sha256, so one recording serves every fixture containing the same page. A replay recorded with another prompt version is refused. |
