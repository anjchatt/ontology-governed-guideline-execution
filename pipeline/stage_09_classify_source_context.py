#!/usr/bin/env python3
"""Phase 2 / Stage 7: build governed source-context roles for the validated baseline.

This stage does NOT modify the Stage 1-6 canonical baseline. It creates a new
applicability-phase run linked to an immutable baseline run and classifies each
source condition occurrence by its operational role.

Design principles:
- keep source provenance intact
- do not turn every source phrase into a patient diagnosis
- distinguish clinical conditions from triggers, screening targets, population
  contexts, and procedure-policy statements
- preserve recommendation polarity such as INVESTIGATIONAL or
  NOT_RECOMMENDED_ROUTINE when explicitly present in the reviewed source
- fail closed if a duplicate-name source context has not been explicitly
  reviewed
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, Optional

from graphdb_common import (
    add_connection_args,
    connect,
    executemany,
    new_run_id,
    normalize_text,
    rows_as_dicts,
    scalar,
)


DUPLICATE_REVIEW_METHOD = "DUPLICATE_CONTEXT_REVIEW_V1"
DEFAULT_METHOD = "CONSERVATIVE_SOURCE_ROLE_V1"


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--baseline-run-id", required=True,
                   help="Validated Stage 1-6 baseline run UUID.")
    p.add_argument("--applicability-run-id", default=None,
                   help="Optional Phase-2 run UUID. A new UUID is generated when omitted.")
    return p.parse_args()


def ensure_tables(cur) -> None:
    cur.execute("""
    IF OBJECT_ID('graph.ac_applicability_run','U') IS NULL
    CREATE TABLE graph.ac_applicability_run(
        applicability_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        status VARCHAR(40) NOT NULL,
        current_stage VARCHAR(80) NULL,
        started_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        updated_at DATETIME2(3) NULL,
        source_context_count INT NULL,
        duplicate_group_count INT NULL,
        duplicate_row_count INT NULL,
        review_required_count INT NULL,
        error_message NVARCHAR(4000) NULL
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_source_context_role','U') IS NULL
    CREATE TABLE graph.ac_source_context_role(
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        condition_key VARCHAR(128) NOT NULL,
        source_condition_name NVARCHAR(1000) NOT NULL,
        normalized_condition_name NVARCHAR(1000) NOT NULL,
        section_id VARCHAR(60) NULL,
        policy_code VARCHAR(100) NULL,
        source_page INT NULL,
        semantic_type VARCHAR(60) NULL,
        mapping_status VARCHAR(30) NULL,
        canonical_condition_code VARCHAR(100) NULL,
        canonical_family VARCHAR(100) NULL,
        source_role VARCHAR(80) NOT NULL,
        recommendation_polarity VARCHAR(60) NOT NULL,
        patient_match_mode VARCHAR(80) NOT NULL,
        context_state VARCHAR(80) NULL,
        canonicalization_action VARCHAR(120) NOT NULL,
        canonical_target_hint VARCHAR(120) NULL,
        review_status VARCHAR(60) NOT NULL,
        decision_method VARCHAR(80) NOT NULL,
        decision_note NVARCHAR(2000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_source_context_role PRIMARY KEY(applicability_run_id, condition_key)
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_applicability_validation_issue','U') IS NULL
    CREATE TABLE graph.ac_applicability_validation_issue(
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,
        issue_id BIGINT IDENTITY(1,1) NOT NULL,
        severity VARCHAR(20) NOT NULL,
        issue_type VARCHAR(100) NOT NULL,
        object_key NVARCHAR(500) NULL,
        details NVARCHAR(3000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_applicability_validation_issue PRIMARY KEY(applicability_run_id, issue_id)
    )
    """)


def default_decision(row: Dict[str, Any]) -> Dict[str, Any]:
    semantic = (row.get("semantic_type") or "").strip().upper()
    mapping_status = (row.get("mapping_status") or "").strip().upper()

    if mapping_status == "APPROVED_BASELINE":
        return dict(
            source_role="CLINICAL_CONDITION",
            recommendation_polarity="BASELINE_SUPPORTED",
            patient_match_mode="ELIGIBLE_WITH_GOVERNED_PROFILE",
            context_state=None,
            canonicalization_action="KEEP_APPROVED_CANONICAL",
            canonical_target_hint=row.get("canonical_condition_code"),
            review_status="APPROVED_BASELINE",
            decision_method="APPROVED_BASELINE_INHERITANCE",
            decision_note="Existing validated Diabetes/Hypertension/Obesity baseline mapping.",
        )

    if semantic in {"CONTEXT_OR_RULE_TRIGGER", "IMAGING_TRIGGER"}:
        return dict(
            source_role="CONTEXT_TRIGGER" if semantic == "CONTEXT_OR_RULE_TRIGGER" else "IMAGING_TRIGGER",
            recommendation_polarity="UNKNOWN",
            patient_match_mode="EVIDENCE_TRIGGER_ONLY",
            context_state=None,
            canonicalization_action="PRESERVE_SOURCE_CONTEXT",
            canonical_target_hint=None,
            review_status="REVIEW_REQUIRED",
            decision_method=DEFAULT_METHOD,
            decision_note="Trigger-like source phrase. Do not treat as an independent patient diagnosis.",
        )

    if semantic == "SCREENING_STATE":
        return dict(
            source_role="SCREENING_CONTEXT",
            recommendation_polarity="UNKNOWN",
            patient_match_mode="EVIDENCE_TRIGGER_ONLY",
            context_state=None,
            canonicalization_action="PRESERVE_SOURCE_CONTEXT",
            canonical_target_hint=None,
            review_status="REVIEW_REQUIRED",
            decision_method=DEFAULT_METHOD,
            decision_note="Screening context requires evidence-specific matching, not diagnosis matching.",
        )

    if semantic in {
        "DEMOGRAPHIC_RISK", "LIFESTYLE_RISK", "EXPOSURE", "HISTORY_OR_PRIOR_RISK",
        "CURRENT_PREGNANCY_RISK", "HEALTH_CONDITION_RISK", "PREGNANCY_RISK",
        "HIGH_RISK_INDICATION",
    }:
        return dict(
            source_role="RISK_OR_ELIGIBILITY_CONTEXT",
            recommendation_polarity="UNKNOWN",
            patient_match_mode="GOVERNED_PROFILE_REQUIRED",
            context_state=None,
            canonicalization_action="PRESERVE_SOURCE_CONTEXT",
            canonical_target_hint=None,
            review_status="REVIEW_REQUIRED",
            decision_method=DEFAULT_METHOD,
            decision_note="Risk/exposure/history context may be matchable later, but requires a governed patient evidence profile.",
        )

    if semantic in {
        "MATERNAL_CONDITION_OR_FINDING", "FETAL_CONDITION_OR_FINDING", "PREGNANCY_CONDITION",
        "PREGNANCY_COMPLICATION", "AMNIOTIC_FLUID_CONDITION", "PLACENTAL_OR_CORD_CONDITION",
        "INFECTION", "TRAUMA",
    }:
        return dict(
            source_role="CLINICAL_CONCEPT_CANDIDATE",
            recommendation_polarity="UNKNOWN",
            patient_match_mode="GOVERNED_PROFILE_REQUIRED",
            context_state=None,
            canonicalization_action="PRESERVE_SOURCE_CONTEXT",
            canonical_target_hint=None,
            review_status="REVIEW_REQUIRED",
            decision_method=DEFAULT_METHOD,
            decision_note="Clinical-looking source concept remains review-required until a patient evidence profile is approved.",
        )

    return dict(
        source_role="SOURCE_CONTEXT_CANDIDATE",
        recommendation_polarity="UNKNOWN",
        patient_match_mode="GOVERNED_PROFILE_REQUIRED",
        context_state=None,
        canonicalization_action="PRESERVE_SOURCE_CONTEXT",
        canonical_target_hint=None,
        review_status="REVIEW_REQUIRED",
        decision_method=DEFAULT_METHOD,
        decision_note="Conservative default. No automatic patient-condition interpretation.",
    )


def reviewed_duplicate_decision(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Reviewed structural interpretation for the 18 repeated normalized-name groups.

    These decisions preserve source meaning and determine operational role only.
    They are not autonomous clinical recommendations and do not create patient
    matches by themselves.
    """
    n = normalize_text(row.get("normalized_condition_name") or row.get("condition_name"))
    section = normalize_text(row.get("section_id"))
    quote = normalize_text(row.get("source_quote"))
    category = normalize_text(row.get("condition_category"))

    def d(role, polarity, match_mode, action, target=None, state=None, note=""):
        return dict(
            source_role=role,
            recommendation_polarity=polarity,
            patient_match_mode=match_mode,
            context_state=state,
            canonicalization_action=action,
            canonical_target_hint=target,
            review_status="DESIGN_REVIEWED_PENDING_CLINICAL",
            decision_method=DUPLICATE_REVIEW_METHOD,
            decision_note=note,
        )

    if n == "cervical shortening":
        return d("CLINICAL_FINDING", "CROSS_REFERENCE", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_SHARED_CONCEPT_PRESERVE_SOURCE_ROLE", "CERVICAL_SHORTENING",
                 note="Same clinical finding appears in different guideline contexts; preserve both provenance paths.")

    if n == "decreased fetal movement":
        if section == "ob-19.2":
            return d("CLINICAL_FINDING", "CONDITIONAL", "EVIDENCE_MATCH_CANDIDATE",
                     "MERGE_TO_SHARED_CONCEPT_PRESERVE_SOURCE_ROLE", "DECREASED_FETAL_MOVEMENT",
                     note="Complaint-driven occurrence.")
        return d("HIGH_RISK_TRIGGER", "CONDITIONAL", "EVIDENCE_TRIGGER_ONLY",
                 "MERGE_TO_SHARED_CONCEPT_PRESERVE_SOURCE_ROLE", "DECREASED_FETAL_MOVEMENT",
                 note="High-risk indication occurrence; same concept, different operational role.")

    if n == "documented transabdominal attempt fails to visualize cervix":
        return d("IMAGING_TRIGGER", "CONDITIONAL", "EVIDENCE_TRIGGER_ONLY",
                 "MERGE_TO_SHARED_TRIGGER", "TA_CERVIX_NOT_VISUALIZED",
                 note="Procedure eligibility trigger, not a patient diagnosis.")

    if n == "early- or late-onset fgr":
        return d("PROCEDURE_POLICY_CONTEXT", "NOT_RECOMMENDED_ROUTINE", "NOT_DIRECT_PATIENT_CONDITION",
                 "KEEP_POLICY_CONTEXT_NOT_DIRECT_CONDITION", "FGR",
                 note="Source statement is about Doppler use not being recommended for routine management.")

    if n == "excessive marijuana/cannabinoids/thc use in 2nd and/or 3rd trimesters":
        role = "EXPOSURE" if category == "exposure" else "RISK_FACTOR_REFERENCE"
        return d(role, "CROSS_REFERENCE_OR_RISK_CONTEXT", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_SHARED_CONCEPT_PRESERVE_SOURCE_ROLE", "EXCESSIVE_CANNABIS_EXPOSURE_LATE_PREGNANCY",
                 note="Exposure and high-risk-group occurrences should share a parent while preserving role.")

    if n == "fetal growth restriction (fgr)":
        return d("CLINICAL_CONDITION_CONTEXT", "CONDITIONAL", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_FGR_PARENT_PRESERVE_CONTEXT", "FGR",
                 note="FGR appears in multiple-gestation and general FGR guideline contexts.")

    if n == "fetal hydrops":
        return d("CLINICAL_CONDITION_CONTEXT", "CROSS_REFERENCE_OR_CONDITIONAL", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_FETAL_HYDROPS_PARENT_PRESERVE_CONTEXT", "FETAL_HYDROPS",
                 note="Same fetal condition appears in echocardiography and hydrops/anemia cross-reference contexts.")

    if n == "high risk pregnancy":
        return d("GROUP_OR_POLICY_CONTEXT", "CONTEXT_ONLY", "NOT_DIRECT_PATIENT_CONDITION",
                 "KEEP_AS_GROUP_POLICY_CONTEXT", "HIGH_RISK_PREGNANCY_CONTEXT",
                 note="High-risk pregnancy is a policy/group context here, not an independent disease to match directly.")

    if n == "increased risk for a fetal abnormality":
        return d("ELIGIBILITY_TRIGGER", "CONDITIONAL", "EVIDENCE_TRIGGER_ONLY",
                 "MERGE_TO_SHARED_ELIGIBILITY_TRIGGER", "INCREASED_FETAL_ABNORMALITY_RISK",
                 note="Eligibility/access-context trigger rather than a confirmed fetal diagnosis.")

    if n == "major fetal anomaly":
        if section == "ob-9.2":
            role = "CLINICAL_FINDING"
            match_mode = "GOVERNED_PROFILE_REQUIRED"
        else:
            role = "RISK_GROUP_CONDITION_REFERENCE"
            match_mode = "EVIDENCE_TRIGGER_ONLY"
        return d(role, "CROSS_REFERENCE_OR_CONDITIONAL", match_mode,
                 "MERGE_TO_MAJOR_FETAL_ANOMALY_PARENT_PRESERVE_ROLE", "MAJOR_FETAL_ANOMALY",
                 note="Umbrella concept appears as both risk-group reference and clinical finding.")

    if n == "neural tube defects":
        if section == "ob-6.2":
            return d("SCREENING_TARGET", "SCREENING_CONTEXT", "NOT_DIRECT_PATIENT_CONDITION",
                     "MERGE_TO_NTD_PARENT_PRESERVE_SCREENING_ROLE", "NEURAL_TUBE_DEFECT",
                     note="Screening target occurrence should not establish the diagnosis.")
        return d("CLINICAL_CONDITION", "CONDITION_CONTEXT", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_NTD_PARENT_PRESERVE_SCREENING_ROLE", "NEURAL_TUBE_DEFECT",
                 note="Clinical-condition occurrence.")

    if n == "oligohydramnios":
        return d("CLINICAL_CONDITION_CONTEXT", "CONDITIONAL", "GOVERNED_PROFILE_REQUIRED",
                 "MERGE_TO_OLIGOHYDRAMNIOS_PARENT_PRESERVE_CONTEXT", "OLIGOHYDRAMNIOS",
                 note="Same condition appears in dedicated and Doppler/FGR contexts.")

    if n == "placenta previa":
        if "persistent placenta previa" in quote:
            state = "PERSISTENT"
        elif "suspected placenta previa" in quote:
            state = "SUSPECTED"
        else:
            state = "UNRESOLVED_STATE"
        return d("CLINICAL_STATE", "CONDITIONAL", "STATE_SPECIFIC_PROFILE_REQUIRED",
                 "KEEP_STATE_DISTINCT_UNDER_PLACENTA_PREVIA_PARENT", "PLACENTA_PREVIA", state,
                 note="Suspected and persistent placenta previa must remain distinct operational states.")

    if n == "preeclampsia":
        if section == "ob-28.9":
            return d("PROCEDURE_POLICY_CONTEXT", "INVESTIGATIONAL", "NOT_DIRECT_PATIENT_CONDITION",
                     "MERGE_TO_PREECLAMPSIA_PARENT_PRESERVE_POLICY_ROLE", "PREECLAMPSIA",
                     note="This source occurrence states prediction use is investigational; it is not the patient-condition definition.")
        if section == "ob-9.8":
            return d("CLINICAL_CONDITION", "DEFINITIONAL", "GOVERNED_PROFILE_REQUIRED",
                     "MERGE_TO_PREECLAMPSIA_PARENT_PRESERVE_POLICY_ROLE", "PREECLAMPSIA",
                     note="Clinical-condition definition occurrence.")
        return None

    if n == "singleton gestations without a prior spontaneous ptb":
        return d("POPULATION_ELIGIBILITY_CONTEXT", "NOT_UNIVERSALLY_MANDATED", "POPULATION_PROFILE_REQUIRED",
                 "MERGE_TO_SHARED_POPULATION_CONTEXT", "SINGLETON_NO_PRIOR_SPONTANEOUS_PTB",
                 note="Population/screening-policy context, not a disease.")

    if n in {
        "transabdominal cervical length (cl) ≤3.6 cm",
        "transabdominal cervical length ≤3.6 cm",
    }:
        return d("THRESHOLD_TRIGGER", "CONDITIONAL", "EVIDENCE_TRIGGER_ONLY",
                 "MERGE_TO_CERVICAL_LENGTH_THRESHOLD_TRIGGER", "TA_CERVICAL_LENGTH_LE_3_6_CM",
                 note="Threshold-based trigger. Wording variants should resolve to one reviewed trigger concept.")

    if n == "twin anemia polycythemia sequence":
        role = "PROCEDURE_INDICATION_CONTEXT" if section == "ob-28.9" else "CLINICAL_CONDITION"
        mode = "EVIDENCE_TRIGGER_ONLY" if section == "ob-28.9" else "GOVERNED_PROFILE_REQUIRED"
        return d(role, "CONDITIONAL_OR_CONTEXT", mode,
                 "MERGE_TO_TAPS_PARENT_PRESERVE_ROLE", "TWIN_ANEMIA_POLYCYTHEMIA_SEQUENCE",
                 note="Same TAPS concept appears as a disease and as a Doppler indication context.")

    return None


def main():
    args = parse_args()
    baseline_run_id = new_run_id(args.baseline_run_id)
    applicability_run_id = new_run_id(args.applicability_run_id)
    conn = connect(args)

    try:
        cur = conn.cursor()
        ensure_tables(cur)

        baseline = rows_as_dicts(cur, """
            SELECT run_id, status, current_stage
              FROM graph.ac_pipeline_run
             WHERE run_id=?
        """, baseline_run_id)
        if not baseline:
            raise RuntimeError(f"Baseline run not found: {baseline_run_id}")
        if baseline[0]["status"] != "CANONICAL_BASELINE_READY":
            raise RuntimeError(
                f"Baseline run is not publishable: status={baseline[0]['status']} "
                f"stage={baseline[0]['current_stage']}"
            )

        existing = rows_as_dicts(cur, """
            SELECT baseline_run_id
              FROM graph.ac_applicability_run
             WHERE applicability_run_id=?
        """, applicability_run_id)
        if existing and str(existing[0]["baseline_run_id"]) != baseline_run_id:
            raise RuntimeError("Existing applicability_run_id points to a different baseline run.")

        if not existing:
            cur.execute("""
                INSERT INTO graph.ac_applicability_run(
                    applicability_run_id, baseline_run_id, status, current_stage
                ) VALUES (?, ?, 'RUNNING', 'SOURCE_CONTEXT_ROLE_BUILD')
            """, applicability_run_id, baseline_run_id)
        else:
            cur.execute("""
                UPDATE graph.ac_applicability_run
                   SET status='RUNNING', current_stage='SOURCE_CONTEXT_ROLE_BUILD',
                       updated_at=SYSUTCDATETIME(), error_message=NULL
                 WHERE applicability_run_id=?
            """, applicability_run_id)

        cur.execute("DELETE FROM graph.ac_source_context_role WHERE applicability_run_id=?", applicability_run_id)
        cur.execute("DELETE FROM graph.ac_applicability_validation_issue WHERE applicability_run_id=?", applicability_run_id)

        rows = rows_as_dicts(cur, """
            SELECT
                sc.condition_key,
                sc.condition_name,
                sc.normalized_condition_name,
                sc.condition_category,
                sc.definition_or_trigger,
                sc.section_id,
                sc.policy_code,
                sc.source_page,
                sc.source_quote,
                sem.semantic_type,
                sem.review_required AS semantic_review_required,
                m.mapping_status,
                m.canonical_condition_code,
                cc.canonical_family
            FROM graph.ac_source_condition sc
            JOIN graph.ac_condition_semantics sem
              ON sem.run_id=sc.run_id
             AND sem.condition_key=sc.condition_key
            JOIN graph.ac_condition_canonical_map m
              ON m.run_id=sc.run_id
             AND m.condition_key=sc.condition_key
            JOIN graph.ac_canonical_condition cc
              ON cc.run_id=m.run_id
             AND cc.canonical_condition_code=m.canonical_condition_code
            WHERE sc.run_id=?
            ORDER BY sc.normalized_condition_name, sc.section_id, sc.source_page, sc.condition_key
        """, baseline_run_id)
        if not rows:
            raise RuntimeError("No source conditions found for the validated baseline run.")

        duplicate_names = rows_as_dicts(cur, """
            SELECT normalized_condition_name, COUNT(*) AS row_count
              FROM graph.ac_source_condition
             WHERE run_id=?
             GROUP BY normalized_condition_name
            HAVING COUNT(*) > 1
        """, baseline_run_id)
        duplicate_name_set = {normalize_text(x["normalized_condition_name"]) for x in duplicate_names}

        insert_rows = []
        unreviewed_duplicate_rows = []
        duplicate_row_count = 0

        for row in rows:
            normalized_name = normalize_text(row.get("normalized_condition_name") or row.get("condition_name"))
            is_duplicate_context = normalized_name in duplicate_name_set

            decision = reviewed_duplicate_decision(row) if is_duplicate_context else None
            if is_duplicate_context:
                duplicate_row_count += 1
                if decision is None:
                    unreviewed_duplicate_rows.append(
                        f"{row.get('condition_name')} | {row.get('section_id')} | page {row.get('source_page')}"
                    )

            if decision is None:
                decision = default_decision(row)

            insert_rows.append((
                applicability_run_id,
                baseline_run_id,
                str(row["condition_key"]),
                row.get("condition_name"),
                row.get("normalized_condition_name"),
                row.get("section_id"),
                row.get("policy_code"),
                row.get("source_page"),
                row.get("semantic_type"),
                row.get("mapping_status"),
                row.get("canonical_condition_code"),
                row.get("canonical_family"),
                decision["source_role"],
                decision["recommendation_polarity"],
                decision["patient_match_mode"],
                decision.get("context_state"),
                decision["canonicalization_action"],
                decision.get("canonical_target_hint"),
                decision["review_status"],
                decision["decision_method"],
                decision.get("decision_note"),
            ))

        if unreviewed_duplicate_rows:
            details = "; ".join(unreviewed_duplicate_rows[:20])
            cur.execute("""
                INSERT INTO graph.ac_applicability_validation_issue(
                    applicability_run_id,severity,issue_type,object_key,details
                ) VALUES (?, 'ERROR', 'UNREVIEWED_DUPLICATE_SOURCE_CONTEXT', 'DUPLICATE_CONTEXT', ?)
            """, applicability_run_id, details)
            raise RuntimeError(
                f"Fail-closed: {len(unreviewed_duplicate_rows)} duplicate source-context rows "
                "do not have an explicit Stage-7 review decision."
            )

        executemany(cur, """
            INSERT INTO graph.ac_source_context_role(
                applicability_run_id, baseline_run_id, condition_key,
                source_condition_name, normalized_condition_name,
                section_id, policy_code, source_page,
                semantic_type, mapping_status, canonical_condition_code, canonical_family,
                source_role, recommendation_polarity, patient_match_mode,
                context_state, canonicalization_action, canonical_target_hint,
                review_status, decision_method, decision_note
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, insert_rows)

        loaded = scalar(cur, "SELECT COUNT(*) FROM graph.ac_source_context_role WHERE applicability_run_id=?", applicability_run_id)
        if int(loaded or 0) != len(rows):
            raise RuntimeError(f"Source-context row count mismatch: loaded={loaded}, expected={len(rows)}")

        reviewed_duplicate_rows = scalar(cur, """
            SELECT COUNT(*)
              FROM graph.ac_source_context_role r
             WHERE r.applicability_run_id=?
               AND r.decision_method=?
        """, applicability_run_id, DUPLICATE_REVIEW_METHOD)
        if int(reviewed_duplicate_rows or 0) != duplicate_row_count:
            raise RuntimeError(
                f"Duplicate review coverage mismatch: reviewed={reviewed_duplicate_rows}, "
                f"expected_duplicate_rows={duplicate_row_count}"
            )

        # Baseline-approved conditions must remain direct clinical-condition roles.
        bad_baseline = scalar(cur, """
            SELECT COUNT(*)
              FROM graph.ac_source_context_role
             WHERE applicability_run_id=?
               AND mapping_status='APPROVED_BASELINE'
               AND (
                    source_role <> 'CLINICAL_CONDITION'
                    OR patient_match_mode <> 'ELIGIBLE_WITH_GOVERNED_PROFILE'
               )
        """, applicability_run_id)
        if bad_baseline:
            raise RuntimeError(f"Approved baseline role validation failed: bad rows={bad_baseline}")

        review_required_count = scalar(cur, """
            SELECT COUNT(*)
              FROM graph.ac_source_context_role
             WHERE applicability_run_id=?
               AND review_status IN ('REVIEW_REQUIRED','DESIGN_REVIEWED_PENDING_CLINICAL')
        """, applicability_run_id)

        cur.execute("""
            UPDATE graph.ac_applicability_run
               SET status='SOURCE_CONTEXT_ROLES_READY',
                   current_stage='SOURCE_CONTEXT_ROLE_COMPLETE',
                   updated_at=SYSUTCDATETIME(),
                   source_context_count=?,
                   duplicate_group_count=?,
                   duplicate_row_count=?,
                   review_required_count=?,
                   error_message=NULL
             WHERE applicability_run_id=?
        """, int(loaded or 0), len(duplicate_names), duplicate_row_count,
             int(review_required_count or 0), applicability_run_id)

        conn.commit()

        print("PASS: Stage 7 source-context role layer built.")
        print(f"Baseline run ID:      {baseline_run_id}")
        print(f"Applicability run ID: {applicability_run_id}")
        print(f"Source context rows:  {loaded}")
        print(f"Duplicate groups:     {len(duplicate_names)}")
        print(f"Duplicate rows:       {duplicate_row_count}")
        print(f"Reviewed duplicate rows: {reviewed_duplicate_rows}")
        print(f"Review-required/design-reviewed rows: {review_required_count}")
        print("Baseline graph tables were not modified.")

    except Exception as exc:
        try:
            cur = conn.cursor()
            cur.execute("""
                IF EXISTS (SELECT 1 FROM graph.ac_applicability_run WHERE applicability_run_id=?)
                UPDATE graph.ac_applicability_run
                   SET status='FAILED', current_stage='SOURCE_CONTEXT_ROLE_BUILD',
                       updated_at=SYSUTCDATETIME(), error_message=?
                 WHERE applicability_run_id=?
            """, applicability_run_id, str(exc)[:3900], applicability_run_id)
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
