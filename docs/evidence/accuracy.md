# Extraction accuracy (evidence E-05)

Model `qwen3-vl:8b-instruct` (70e58e37beb15464e19), ollama 0.40.21, prompt `p1`, recorded 2026-12-06T22:41:38+00:00. Fixture set: `fixtures/manifest.yaml` (synthetic data only). Pipeline: real intake, real OCR, replayed model answers, the schema & source gate.

| Measure | Result |
|---|---|
| Document type correct | 99 / 99 (100.0%) |
| Governing dates correct | 62 / 63 (98.4%) |
| Dates wrong / missing / extra | 0 / 1 / 0 |
| Answer parts refused by the gate | 5 |
| Documents with extraction failed | 0 |
| Rule outcomes correct if every candidate were accepted unchecked | 104 / 105 |
| **False satisfied** (reported satisfied, truth not) under that worst case | **0** |

The worst case skips human review on purpose. In the real flow every value is confirmed against its page before evaluation, and a value the reviewer cannot confirm is rejected, which makes the item unresolved, never satisfied.

## Extraction differences from ground truth

- deg-scans/medical-certificate.png: expiration_date missing, truth 2027-01-20

## Outcome differences under the worst case

- deg-scans: RS-06: missing (truth satisfied)
