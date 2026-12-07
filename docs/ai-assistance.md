# AI assistance log

This records material AI assistance in building the prototype, how the AI-generated work was validated, and which outputs were revised or rejected. The same log is part of the final report. Earlier design-phase AI use is recorded in Appendix C of the Assignment 2 design report.

Claude (Anthropic) was used as a pair programmer throughout. It proposed code, tests, and explanations from the design-phase report. The author reviewed each proposal, ran the tests and the walkthrough, and made every commit.

**Material assistance.** Turning the design (states, store schema, processing rules) into code and tests; generating synthetic fixture pages; writing the Ollama client and the gate; diagnosing defects; drafting the README and this report from the author's decisions.

**Outputs revised or rejected**

| AI output | What happened | Outcome |
|---|---|---|
| A forbidden-word test that banned "cdl" from the prompt | Wrong assumption: the word appears legitimately in the CDLIS record's description | Test narrowed to what FR-21 actually forbids (class, rules, severity) |
| Tests assuming fixture pages were identical across folders | Wrong: the generator stamps each folder, so every page is unique | Tests and replay keying (sha256 per file) corrected; recording needs 99 calls |
| Rule-id parsing in a test | The test's assumption about the id format was wrong | Test corrected; the code was right |
| OCR through the `pytesseract` package | Revised with the author: an extra dependency for a thin wrapper | Tesseract called directly; its version recorded per run |
| Model choice | Candidates proposed; the choice was revised with the author for the available hardware | `qwen3-vl:8b-instruct`, fitted to the available GPU |
| Unreadable-file linking only in a separate section | The author found it in the wrong place during the walkthrough | Link offered beside the decision (commit 29) |
| Review-summary label | Read as per-round counts | Relabelled (commit 28) |
| "Driver shown by folder name" and "superseded on both MVRs" | Explained to the author, who confirmed both as intended | Kept, and documented in the README |
| Ollama command-line test of an image path with spaces | The CLI silently dropped the image and the model **invented an answer** | Illustrates why every value is gated and reviewed; the pipeline uses the API, which is unaffected |
| Recording run hit `HTTP 500 CUDA error` on 2 pages | Transient GPU fault | Recorder now keeps earlier answers and retries a failed page once (commit 27) |
| Two **Must** requirements with no direct test (FR-05, NFR-11) | Found in the final requirement-to-evidence check | Two test-only checks added at code freeze |
| Reviewer could not correct an already-accepted value from the workbench | Found by an automated headless-browser run of every walkthrough case; the review service supported it, but the page offered no control | A *Change* link on accepted values (commit 30), with two workbench tests; all cases re-run in the browser |

**Validation of AI-generated work.** Every functional claim in the README and the final report rests on a test or a recorded run, not on the assistant's statement. The ground truth in `fixtures/manifest.yaml` was written by hand against the regulation, not computed by the system. The accuracy numbers come from real model answers on the author's machine.
