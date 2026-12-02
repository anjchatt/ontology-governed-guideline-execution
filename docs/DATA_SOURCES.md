# Data sources and intended use

**eviCore:** Guideline source for rule extraction and reference tables. Record the title, year/version, canonical URL, retrieved date, file SHA-256, and use/redistribution rights in a private source manifest. The source PDF and extracted extended quotes are not distributed here. Public access is not a license to republish guideline or CPT text.

**Synthea:** Public synthetic-patient CSV files serve the separate controlled validation branch. Scenarios/overlays must be described and made available when safe. Do not transfer results from earlier patient cohorts into Synthea experiments.

**UCI:** No data loader for a verified pregnancy-imaging UCI dataset is presently included. Add an appropriate source and mapping only after verifying semantics. For general-purpose EDA, an independent UCI example can be a separate appendix, not evidence of prenatal guideline correctness.

**CDC/NCHS (optional):** The national public-data missingness analysis is retained under `optional_public_cdc/`. Natality records do not run the prenatal decision engine and must not be described as clinical confirmation.

**Excluded:** The original engineering patient cohort, its preparation scripts, historical patient-level validation inputs, clinician workbooks, embeddings, and related research outputs. No patient-level findings from that cohort are claimed in the public-data workflow.
