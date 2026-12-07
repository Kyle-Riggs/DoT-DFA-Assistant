# DoT-DFA-Assistant

**Driver Qualification File Audit Assistant.** This is a local prototype for a small motor carrier. A compliance manager points it at one driver's folder of untagged scans. Every file is registered, and a local vision model proposes each document's type and governing dates. The manager checks every value against its page. A deterministic rule engine then checks the folder against 49 CFR § 391.51(b), and after the manager reviews the findings, the prototype exports a gap report.

[![CI](https://github.com/Kyle-Riggs/DoT-DFA-Assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/Kyle-Riggs/DoT-DFA-Assistant/actions/workflows/ci.yml)

Repository: <https://github.com/Kyle-Riggs/DoT-DFA-Assistant> · Course: CEN 4010 Final Project · Author: Kyle Riggs · License: [MIT](LICENSE)

## Boundaries

These hold everywhere in the code, and tests check them.

- The output is a **reviewable work product, not a qualification decision**.
- Every finding cites the regulation and, where a document is involved, its **source file and page**.
- Values a model proposes stay **candidates** until a person accepts or corrects them. Evaluation never runs on a candidate.
- **No item is ever reported satisfied** on a document that was not read or whose dates were not validated (FR-20, FR-22).
- A model never decides whether a requirement is satisfied, what the severity is, or who is qualified (NFR-11).
- **Nothing leaves the machine.** The model runtime must be on loopback, and the review workbench binds to 127.0.0.1. Source files are never modified.
- **Synthetic data only.** Do not put real driver records in this repository.

---

## 1. Purpose

A motor carrier must keep a driver qualification file for every driver (49 CFR § 391.51). At a small carrier these files are folders of scans with no tags. Nobody knows what is missing or stale until an audit finds it, and an expired medical certificate means the driver is not qualified to drive at all. This prototype gives the compliance manager three things for one driver:

- a list of what is **missing, out of date, unreadable, or unresolved**, each item with a regulation citation and a source page;
- a separate **escalation set** of disqualifying conditions to act on before the driver next operates;
- an audit trail of every decision the manager made.

## 2. Architecture

![Solution architecture](docs/figures/fig2-solution-architecture.png)

*Figure: solution architecture as built (updated from the Assignment 2 design to drop the unbuilt roster summary and run comparison, and to show replay mode). The model only proposes values. The gate, the reviewer, and the rule engine decide what counts. I-n labels are the interfaces specified in the design report.*

| Component | What it does | Module |
|---|---|---|
| Intake & Registration | Validates the run request; registers every file exactly once (sha256, size, type); unopenable files become *unreadable* with a reason | `intake.py` |
| Document Preparation | Pins the rule set (id, version, sha256); runs Tesseract OCR per page; a page with no usable text makes the document *unreadable* | `preparation.py`, `ocr.py` |
| Extraction Service | Sends each readable page image to the local model (Ollama, temperature 0, JSON schema output), or replays recorded answers | `extraction.py`, `model.py`, `prompt.py` |
| Schema & Source Gate | Admits only offered types, declared date fields, valid dates, and in-range page references. It never repairs an answer; refused parts go to the unresolved set | `gate.py` |
| Review Workbench | Local browser UI. The reviewer accepts, corrects, or rejects each value beside its page, then each finding, and can link an unreadable file to the item it appears to be | `workbench.py`, `review.py` |
| Rule Evaluation | Pure, deterministic function of the validated values, driver class, evaluation date, and pinned rule set. No model call | `evaluation.py`, `evaluation_run.py` |
| Report Composer | Export gate, then a self-contained HTML report and a JSON report, written only inside the report folder | `report.py` |
| Rule Set | `rulesets/v1.yaml`, validated against a JSON schema; versions are never edited in place | `ruleset.py` |
| Run Record Store | One SQLite file per carrier; append-only (database triggers refuse deletes and value edits) | `store.py`, `schemas/run_store.sql` |
| Command line | `dfa run / review / export / status / resume / record / accuracy` | `cli.py` |

**Run states.** Registered → Prepared → Values in review → Findings in review → Reviewed → Exported. A run can halt from any state. If the rule set is invalid or the model is unavailable, the run can resume. If a source file changed, the run is void. Correcting or rejecting a value after evaluation sends the run back to *Values in review*, and re-evaluation creates a new **round**; earlier rounds are kept.

**Rule set v1** (49 CFR § 391.51(b), interstate property carrier):

| Rule | Required item | Citation | Applies to | Currency | Severity |
|---|---|---|---|---|---|
| RS-01 | Application for employment | § 391.51(b)(1) | all | none | recordkeeping |
| RS-02 | MVR at hire (earliest MVR) | § 391.51(b)(2) | all | none | recordkeeping |
| RS-03 | Road test certificate or equivalent | § 391.51(b)(3) | all | none | recordkeeping |
| RS-04 | MVR from the annual inquiry (latest MVR) | § 391.51(b)(4) | all | 12 months from inquiry | recordkeeping |
| RS-05 | Note of the annual review | § 391.51(b)(5) | all | 12 months from review | recordkeeping |
| RS-06 | Medical examiner's certificate | § 391.51(b)(6)(i) | non-CDL | until expiration | **disqualifying** |
| RS-07 | CDLIS MVR with medical certification status | § 391.51(b)(6)(ii) | CDL | until expiration | **disqualifying** |
| RS-08 | Medical variance documentation | § 391.51(b)(6)(iii), (b)(7) | variance declared | none | recordkeeping |
| RS-09 | National Registry verification note | § 391.51(b)(8)(i) | non-CDL | none | recordkeeping |

## 3. Repository layout

```
src/dfa_assistant/   the package (modules listed above; schemas/ holds the JSON and SQL schemas)
rulesets/v1.yaml     rule set v1
fixtures/            15 synthetic driver folders, manifest.yaml (ground truth), replay/ (recorded model answers)
tools/               generate_fixtures.py (deterministic fixture generator)
tests/               pytest suite (one file per module)
docs/evidence/       accuracy.md / accuracy.json (extraction accuracy, evidence E-05)
docs/deviations.md   interpretations of, and deviations from, the Assignment 2 design
docs/traceability.md every requirement (FR/NFR): status and the test that proves it
docs/ai-assistance.md AI assistance log: material help, validation, revised and rejected outputs
docs/figures/        architecture figure
runs/, reports/      created at run time (git-ignored)
```

## 4. Setup

The steps below take a Windows machine with nothing installed to a working prototype. Commands are for **PowerShell**. On macOS or Linux, use the alternatives given and write paths with `/` instead of `\`. Open a **new** terminal after each install, so it picks up the new program.

| Step | Needed for | Time |
|---|---|---|
| 1. Python and Git | everything | 5 min |
| 2. Get the code and install it | everything | 2 min |
| 3. Tesseract OCR | running the pipeline (the unit tests skip without it) | 3 min |
| 4. Run the tests | checking the install | 2 min |
| 5. Ollama and the model | **live mode only**. Skip it to use replay mode | 10 min + a 6 GB download |

**Replay mode needs no GPU and no Ollama.** It serves the model answers recorded on the author's machine from `fixtures/replay/qwen3-vl_8b-instruct.json`. Everything else (intake, real OCR, the gate, review, evaluation, report) runs for real. If you don't want to record model answers yourself and run it live, you can stop after step 4 and go straight to [Running it](#6-running-it).

### Step 1. Python 3.10+ and Git

```powershell
winget install -e --id Python.Python.3.12
winget install -e --id Git.Git
```

macOS: `brew install python@3.12 git`. Ubuntu/Debian: `sudo apt install python3 python3-venv git`.
**Check** (in a new terminal): `python --version` shows 3.10 or newer, and `git --version` works. If Windows opens the Microsoft Store instead, use `py --version` and write `py` wherever this README says `python`.

### Step 2. Get the code and install it in a virtual environment

```powershell
git clone https://github.com/Kyle-Riggs/DoT-DFA-Assistant.git
cd DoT-DFA-Assistant
python -m venv .venv
.venv\Scripts\Activate.ps1          # macOS/Linux: source .venv/bin/activate
python -m pip install -e ".[dev]"
```

If PowerShell says *running scripts is disabled on this system*, allow local scripts for your account once, then activate again:

```powershell
Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
.venv\Scripts\Activate.ps1
```

**Check:** the prompt starts with `(.venv)`, and `dfa --help` lists the commands `run, resume, status, review, export, record, accuracy`.
Every later command assumes the environment is active. If `dfa` is not found, activate again, or call it without activating as `.venv\Scripts\python.exe -m dfa_assistant …`.

### Step 3. Tesseract OCR

```powershell
winget install -e --id UB-Mannheim.TesseractOCR
```

macOS: `brew install tesseract`. Ubuntu/Debian: `sudo apt install tesseract-ocr`.
The Windows installer does **not** add Tesseract to PATH, and that is fine: the prototype looks in `C:\Program Files\Tesseract-OCR` (and the per-user install folder) on its own. If you installed it somewhere else, point to it with `$env:DFA_TESSERACT_CMD = "D:\path\to\tesseract.exe"` (set it permanently with `setx DFA_TESSERACT_CMD "D:\path\to\tesseract.exe"` and open a new terminal).
**Check:** `& "C:\Program Files\Tesseract-OCR\tesseract.exe" --version` prints a version (on macOS/Linux: `tesseract --version`). If Tesseract cannot be found, `dfa run` stops before reading any page and says how to fix it; the run stays *Registered* and can be continued with `dfa resume`.

### Step 4. Run the tests

```powershell
.venv\Scripts\python.exe -m pytest           # macOS/Linux: .venv/bin/python -m pytest
```

**Check:** about 2 minutes, then `250 passed, 2 skipped` (the 2 skips are POSIX-only tests that do not apply on Windows; on macOS/Linux all 252 run). The tests that need Tesseract are skipped when it is missing, so a much larger skip count means step 3 is not finished.
Calling pytest through the environment's Python, as above, makes sure the tests run against the installed package. A bare `pytest` can pick up a different Python on PATH.

### Step 5 (live mode only). Ollama and the model

```powershell
winget install -e --id Ollama.Ollama        # or the installer from https://ollama.com
ollama pull qwen3-vl:8b-instruct            # about 6 GB
```

macOS: `brew install ollama` or the installer from ollama.com. Linux: the install script on ollama.com.
Ollama 0.12.7 or newer is needed for this model. It runs in the background on `127.0.0.1:11434`; on Windows and macOS the app starts it, on Linux run `ollama serve` if it is not already running. The author used an NVIDIA RTX 4080 Super (16 GB); a GPU with 8 GB or more is recommended. CPU-only operation was not tested.
**Check:** `ollama --version` shows 0.12.7 or newer and `ollama list` shows `qwen3-vl:8b-instruct`. If Ollama is not running when you start a live run, the run halts with the fix printed and can be continued with `dfa resume` (case F below).

### Starting over

Runs are kept in `runs\carrier.sqlite` and reports in `reports\`. Both are git-ignored. To start from a clean slate, delete both folders; they are recreated on the next run.

## 5. Configuration

| Setting | Default | How to change |
|---|---|---|
| Rule set | `rulesets/v1.yaml` | `dfa run --rules PATH`. Make a new file and version; never edit a pinned one (a changed sha256 is refused) |
| Driver class / variance | none (required) | `--class cdl\|non_cdl`, `--variance`. Taken from you, never inferred from the documents (FR-21) |
| Evaluation date | today | `--date YYYY-MM-DD` (a future date is refused). The fixtures are written for `2026-06-15` |
| Model | none (choose one) | `--replay FILE` or `--model TAG` (plus `--ollama-url`, `--timeout`). The URL must be loopback |
| Tesseract | found on PATH or in the default Windows install folders | environment variable `DFA_TESSERACT_CMD=full\path\to\tesseract.exe` |
| OCR usability threshold | at least 5 words with confidence of 60 or more per page | `OcrSettings` in `ocr.py` (calibration is in `docs/deviations.md`) |
| Run store | `runs/carrier.sqlite` | `--store PATH` (one file per carrier) |
| Report folder | `reports/` | `--reports PATH` on `review` and `export` |
| Workbench port | 8765 on 127.0.0.1 | `dfa review RUN --port N` |

## 6. Running it

### Standing it up (one driver, start to finish)

Run these from the repository folder with the environment active. Always pass `--date 2026-06-15` with the fixtures: they were written for that date, and the default (today) gives different results. `dfa run` prints a run id (32 hex characters); copy it into the next commands.

```powershell
# 1. Register, OCR, and extract one folder (prints the run id and a summary)
dfa run fixtures\sc02a-noncdl-medical-expired --class non_cdl --date 2026-06-15 --replay fixtures\replay\qwen3-vl_8b-instruct.json
#    live model instead: --model qwen3-vl:8b-instruct

# 2. Review in the browser (opens http://127.0.0.1:8765; Ctrl+C to stop)
dfa review <run-id> --reviewer "Your Name"

# 3. Export (or use the Export button in the workbench)
dfa export <run-id>          # writes reports\<run-id>.html and .json

# Any time
dfa status <run-id>          # state, round, counts, and full state history
```

In the workbench you **review values first**: each document type and date is shown beside its page image, and you accept, correct (new value plus reason), or reject (reason). Once no value is a candidate, the rule engine runs and you **review findings**, disqualifying ones first. You can accept a finding, correct its severity or action, or reject it with a reason. Then press *Finish review* and *Export*. If you spot a wrong value after it was accepted, click **Change** next to it in the Values table: correcting or rejecting it re-runs the rules as a new round, and earlier rounds are kept.

### Normal and exception paths (demo walkthrough)

All of these were run end to end by the author with `--date 2026-06-15`, and every exported report was checked against `fixtures/manifest.yaml`.

| Case | Folder (`--class`) | What you do | What you should see |
|---|---|---|---|
| Normal | `sc01-control` (non_cdl) | Accept every value and finding | Every item satisfied; green "no escalation" box |
| A. Disqualifying condition | `sc02a-noncdl-medical-expired` (non_cdl) | Accept everything | RS-06 *out of date*, **disqualifying**, in the red escalation box: "Do not dispatch the driver until …" |
| B. Unreadable file, reviewer link, rejected finding | `sc03-mixed-deficiencies` (non_cdl) | Link `road-test.png` to RS-03; reject the RS-01 finding with a reason | RS-03 *unresolved* (never satisfied, FR-22) with its own *unreadable* finding cross-referenced; RS-05 *out of date*; the rejected finding is counted, not shown |
| C. Reviewer corrects a misread | `sc01-control` (non_cdl) | During value review, correct the medical certificate's expiration date to a past date (e.g. `2026-02-15`), with a reason | RS-06 *out of date* and escalated; the review summary counts one correction, and the action log keeps both the original and the corrected value |
| C2. Correction after evaluation | `sc01-control` (non_cdl) | Accept every value. During findings review, click **Change** next to the medical certificate's `expiration_date` in the Values table and correct it to `2026-02-15`, with a reason | The run goes back for re-evaluation as round 2; RS-06 *out of date* and escalated; round 1 is kept |
| D. Gate refusal on a poor scan | `deg-scans` (non_cdl) | Accept everything offered | The low-resolution medical certificate's date was refused by the gate, so RS-06 is *missing* (escalated) and the refusal appears in the unresolved set. This is the safe direction of error |
| E. Corrupt and zero-byte files | `deg-unreadable-files` (non_cdl) | Link both unreadable files to RS-01 and RS-03 | Both files registered (never dropped); RS-01 and RS-03 *unresolved*, each with an *unreadable* finding |
| F. Model unavailable, then resume | any | Stop Ollama, then run with `--model` | The run halts (*model unavailable*) after preparation, with the fix printed. Start Ollama, then `dfa resume <run-id> --model …`; extraction continues from *Prepared*. Without a GPU, pass `--replay` a file that does not exist: the run stops in *Prepared* with an error, and `dfa resume <run-id> --replay <real file>` continues it |
| G. Export before review | any | `dfa export <run-id>` right after `dfa run` | Export refused, with every open item listed; nothing written |

The test suite also covers these exception paths: an invalid request (missing class, bad folder, future date), an invalid or edited rule set, a source file changed before export (the run is voided), a file added before preparation, malformed model output (one retry, then *extraction failed*), and writes outside the report folder.

### Reading the report

- **The driver is shown by folder name only.** By design the system stores no names, license numbers, or birth dates (data minimisation, NFR-02). Name the folder with your internal driver reference.
- **"Superseded" can appear on both MVR items.** RS-02 (at hire) uses the *earliest* motor vehicle record and RS-04 (annual) uses the *latest*. With two MVRs in the folder, each item lists the other MVR as superseded. That is correct.
- **An unreadable file appears twice when you link it.** The linked item is reported *unresolved*, and the file keeps its own *unreadable* finding (FR-22 requires both). Each one names the other.
- **The review summary counts reviewer actions across all rounds**, so a corrected value is counted in every round it was acted on.

## 7. Testing

```powershell
.venv\Scripts\python.exe -m pytest            # 250 passed, 2 skipped (about 2 minutes)
```

See [Setup step 4](#step-4-run-the-tests) for what the skips mean. CI (`.github/workflows/ci.yml`) runs a gitleaks secret scan over the full history and the test suite on Python 3.10 and 3.12 with Tesseract installed, on every push.

Every requirement is mapped to its status and the test that proves it in [`docs/traceability.md`](docs/traceability.md). In short: all **Must** requirements are met except FR-17, which is partial (no network monitor was run); FR-18 and FR-19 were not built.

**Evidence produced by the tests and tools**

| Evidence | Where |
|---|---|
| E-01 Ground truth: 15 hand-written fixtures, 105 expected rule outcomes | `fixtures/manifest.yaml`, `tests/test_fixture_manifest.py` |
| Rule engine matches ground truth on every fixture, including 11/12/13-month and expires-on-the-day boundaries | `tests/test_evaluation.py`, `tests/test_evaluation_run.py` |
| E-03 Determinism: 20 repeat runs give identical findings | same files, `test_twenty_repeat_runs_*` |
| E-05 Extraction accuracy (live model): types 99/99, governing dates 62/63, **0 false satisfied** | `docs/evidence/accuracy.md` (re-run with `dfa accuracy --replay fixtures\replay\qwen3-vl_8b-instruct.json`) |

"False satisfied" is measured in the worst case, where every candidate is accepted without checking. It shows that even with no human review, the model and gate produced no false compliance on the fixture set. In the real flow, every value is checked by a person.

**Recording model answers yourself** (live mode needed; any model or prompt change must be re-measured, NFR-14):

`dfa record` asks the local model about every unique fixture page (99 pages) and saves the answers as a replay file. By default it **keeps the answers already in that file** and asks only about pages that are missing, so an interrupted recording can be resumed by running the same command again. A failed page is retried once.

To regenerate a replay **from scratch**, for example to check the author's recorded answers on your own machine, add `--fresh`. It ignores every answer already in the output file and asks the model about all 99 pages again (it matters when that file already exists, for example on a second from-scratch run). Use `--out` to write to a new file, so the committed recording is left as it is, then measure the new file:

```powershell
dfa record --model qwen3-vl:8b-instruct --fresh --out fixtures\replay\my-run.json
dfa accuracy --replay fixtures\replay\my-run.json --out docs\evidence\accuracy-my-run
```

Without `--out`, `dfa record` writes to `fixtures\replay\<model>.json` and `dfa accuracy` writes to `docs\evidence\accuracy.md/.json`, which replaces the committed files. Expect small differences between machines: a different GPU, driver, or Ollama version can change a model's answer even at temperature 0, and the accuracy report records the model digest and runtime version so results can be compared.

## 8. Sample data

- `fixtures/` holds 15 **synthetic** driver folders (102 single-page PNGs). Every page is stamped "SYNTHETIC TEST DOCUMENT - NOT A REAL RECORD". See `fixtures/README.md`.
- The sets: control (`sc01`), medical expired for non-CDL and CDL (`sc02a`, `sc02b`), mixed deficiencies (`sc03`), interval boundaries (`bnd-*`), class entered wrongly (`cls-*`), degraded scans and unreadable files (`deg-*`), superseded certificates (`sup-*`), and medical variance (`var-*`).
- Regenerate them with `python tools/generate_fixtures.py` (deterministic for a given Pillow version).
- To try your own folder, put single-page PNG or JPEG scans of **fictitious** documents in a new folder and run `dfa run` with `--model`. Replay mode only knows the fixture pages, because answers are keyed by each file's sha256.

## 9. Limitations

- **Scope.** One driver per run. The roster summary (FR-18) and run-to-run comparison (FR-19) were not built.
- **File formats.** Fixtures are single-page images. PDFs are registered but reported *unreadable* (unsupported type); encrypted PDFs are detected. Multi-page documents are untested.
- **One illegible fixture.** The OCR usability threshold (5 confident words) was calibrated on few cases: the illegible page scored 0, the worst legible degraded scan 26, and the median 57.
- **One model measured.** Accuracy was measured for `qwen3-vl:8b-instruct` on synthetic pages only. Real scans will be worse, which is why every value is reviewed.
- **The gate never repairs.** A correct date written in the wrong format (for example `01/20/2027`) is refused, so the item is reported *missing* and escalated. That is the safe direction, but the reviewer can only adjust or reject that finding, not enter the date.
- **Response time.** A full `dfa run` on the largest fixture took 15.5 s with the live model and 3.1 s in replay (timed run; about 25–30 live runs during development, none over 20 s; the NFR-09 limit is 5 minutes). Review actions felt immediate but were not measured (NFR-10).
- **Findings concern the file, not the truth of documents.** The system does not verify that a certificate was validly issued.
- **No unlinking.** A reviewer's link of an unreadable file cannot be undone in v1; start a new run instead.
- All interpretations of the design are listed in [`docs/deviations.md`](docs/deviations.md).

## 10. AI assistance

The design and code were developed with Claude (Anthropic) as a pair programmer. It proposed code, tests, and explanations; the author reviewed each proposal, ran the tests and the walkthrough, and made every commit. Every claim about behavior rests on a test or a recorded run, not on the assistant's word. [`docs/ai-assistance.md`](docs/ai-assistance.md) lists the material help and each output that was revised or rejected (for example, wrong test assumptions, the OCR wrapper that was dropped, and two Must requirements found untested at code freeze).

## 11. Next steps

- Support multi-page and PDF documents.
- Build the roster summary (FR-18), so a carrier sees every driver at once.
- Compare runs (FR-19), so a closed deficiency shows as closed.
- Measure accuracy on real, consented, redacted scans before any operational use.
- Add a hire date to the run request, so RS-02 can confirm the motor vehicle record was obtained at hire.
- Have a compliance practitioner review rule set v1.

## Contributing and license

See [CONTRIBUTING.md](CONTRIBUTING.md) (synthetic data only, small commits, a test with every behavior change). Released under the [MIT License](LICENSE).
