# Ontology-governed guideline execution

This companion repository contains selected research source files for guideline
extraction, SQL knowledge engineering, ontology and graph construction, and
manuscript-related controlled evaluations. The files were copied from a
specific source commit in the development repository, and renamed for easier
navigation. See `docs/SOURCE_TO_PUBLIC_MANIFEST.csv` for the source revision,
original filenames, and SHA-256 hashes.

## Current status

**Source snapshot for review. Not an end-to-end reproducible public pipeline.**
The numbered stages indicate a reading order, not a fully verified executable
sequence. The public Synthea-to-SQL adapter and selected upstream SQL runs
required by ontology stages are not included. Renamed scripts may still refer
to old filenames or working directories. Correct imports and paths, then test
the intended workflow on a fresh isolated database before claiming it runs.

## Reported results and boundaries

* 246 encoded rules underwent structural field auditing; this is not independent clinical validation.
* The 985-record engineering evaluation exercised 11 rule keys across 235 episodes. The original cohort and its SQL inputs are not supplied here.
* A separate FGR software evaluation tested one activated rule in ten constructed scenarios.
* Offline verifier tests used deliberate faults derived from three synthetic episodes.
* Public CDC/NCHS natality analysis is separate from patient-specific rule execution, and its source-to-state preparation is not included here.

## Inputs and safety

Obtain the applicable published eviCore guideline through an authorized source.
Do not redistribute guideline text, CPT descriptions, or other licensed material
without permission. Synthea provides synthetic patient inputs; the national
natality file is a separate public-use data source. Cloud credentials, database
connections, datasets, and private patient records are not distributed.

Some source scripts can create, modify, or drop SQL objects. Use only a fresh,
isolated database after inspecting side effects. Never use a production database.

The companion source contains experimental code. Clinical correctness,
full external reproducibility, and overall LLM explanation safety have not been established.

## Before a public release

Review every selected script for secrets, private service details, and
redistribution rights. Complete the tool/version disclosure and tested
configuration. Run dependency, syntax, unit, and workflow checks. Do not
claim a complete reproduction until those checks and all required inputs exist.
