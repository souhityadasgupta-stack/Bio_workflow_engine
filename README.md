# bio_workflow_engine

Implements the **Multi-Resource Computational Biology Workflow Specification v2.1**
(`specs/dual-bioinformatics-workflow-spec_v2.1.md`): contracts C1–C7, evidence and
literature packs, the §3.4 project tree, deterministic `[GATE]` checks, the generic
R.1–R.8 module runner, anchor mapping (A1–A6) with the link table, a literature client
with §4.4 verification, and the R3 report verifier (V1–V12).

## Install (Windows, macOS, Linux)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[test]"
pytest
```

Requires Python 3.10+. Runtime dependencies: `pydantic>=2`, `PyYAML`.

## Commands

| Command | What it does | Spec |
|---|---|---|
| `bio-workflow init <root>` | Creates the project tree, copies config templates, writes C1 headers and JSON Schemas | §3.4 |
| `bio-workflow validate --project <root> [--strict] [--preflight]` | Validates configs (C2) and manifests (C1). `--strict` fails on any `[CUSTOMIZE]`/`[MISSING]`/`null` | §5.6, §3.3 |
| `bio-workflow run --project <root> --resource <id> --run-id <YYYYMMDD_hash_label> [--stages R.1:R.8] [--dry-run]` | Runs the R-module for one enabled resource | §2.4 |
| `bio-workflow lit-check --project <root> [--offline]` | L1–L2: retrieves and verifies literature from the approved plan | §4.2–4.4 |
| `bio-workflow verify-report --draft <md> --evidence-pack <json> --literature-pack <json> [--project <root>] [--offline]` | R3: V1–V12, writes `verification.tsv` | §4.6 |

Exit codes: 0 pass, 1 gate/verification failure, 2 incomplete (unconfigured gate, literature
NOT VERIFIED, or V7 skipped offline), 3 usage/config error.

## Rules the code enforces

* **No invented values.** Config templates keep every `[CUSTOMIZE: …]` / `[MISSING: …]`.
  A gate whose threshold is `null` or a placeholder returns `UNCONFIGURED`, never `PASS`.
  Link rules with an unset window/overlap/method are reported "not run", never guessed.
  A stage whose `tool` is a placeholder refuses to run.
* **No fabricated literature.** Records exist only if a live source returned them. Fields
  that fail §4.4 become `[UNVERIFIED / REQUIRES LIVE LOOKUP: <query>]`. With no network,
  every query is listed as unresolved and the pack is `NOT VERIFIED`. All HTTP goes
  through a `Transport`, so tests run offline with a fake.
* **Frozen means frozen.** R.8 writes `artifact_index.tsv` (sha256 per file) and makes the
  tree read-only; a frozen folder is never overwritten (a change is a new `run_id`).
  On Windows, directories cannot be made read-only, so `verify_frozen` (re-hash plus
  added-file check) is the guard.
* **Tag hygiene.** Reports may contain only `[MISSING: …]`, `[SUGGESTED — VERIFY]`
  (em dash) and `[UNVERIFIED / REQUIRES LIVE LOOKUP: …]`, plus `[F-xxxx]`/`[LIT-xxx]` citations.

## Configuring stages (`config/run.yaml`)

Each stage block may name an `adapter`:

| Stage | Key | Adapters |
|---|---|---|
| R.1 | `retrieve` | `local` (files already in `raw/<source_db>/<file_unit_id>/`) |
| R.2, R.3, R.7, R.8 | — | built-in |
| R.4 | `preprocess` | `command`, `qc_only` (the QC gate always runs; `metrics:` points to the metrics TSV) |
| R.5 | `map` | `command`, `skip` |
| R.6 | `quantify` | `command` (must write `feature_by_sample.tsv` + `feature_annotation.tsv` into `{out}`), `processed_matrix` |

`command` is an argv list (no shell), with `{sample} {out} {run_id} {resource} {project}`
substitutions. Register your own adapter with `@bio_workflow.modules.register_adapter("R.6", "name")`.

## Layout

```
config/            templates (all values [CUSTOMIZE]/[MISSING]/null)
src/bio_workflow/  contracts, hashing, scaffold, gates, modules, integration, literature, reporting, cli
tests/             test_contracts.py, test_gates.py, test_verifier.py
```
