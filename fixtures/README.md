# Fixtures

Synthetic driver qualification folders used to test and evaluate the prototype. **Everything here is fictitious**: drivers, carrier, license and registry numbers, and documents. Every page is stamped "SYNTHETIC TEST DOCUMENT - NOT A REAL RECORD". Do not add real records.

- `manifest.yaml`: the ground truth (evidence E-01). It lists every folder, its documents with their true types, dates, and read states, and the expected outcome of each rule entry. It was written by hand, not computed by the system.
- `<fixture-id>/`: one folder per driver, holding single-page PNG documents rendered from the manifest.

## Regenerating

```bash
python tools/generate_fixtures.py
```

Output is deterministic for a given Pillow version. Layouts are loosely modeled on public form templates. Degraded documents are produced on purpose: `skew`, `low_resolution`, `occlusion_partial`, `illegible` (blurred past reading), `corrupt` (truncated PNG), and `zero_byte`.

## Deferred

Multi-page documents and encrypted files need PDF fixtures and will be added later.
