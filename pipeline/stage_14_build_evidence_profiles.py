#!/usr/bin/env python3
"""
Stage 15A - Semantic Evidence Profile Registry

Purpose
-------
Build governed evidence-profile metadata for the 16 Stage-14C semantic parent
concepts using the patient evidence that already exists in
graph.ac_patient_evidence.

This stage DOES NOT:
- change patient care plans,
- mark any new semantic parent executable,
- infer a condition from missing data,
- reinterpret HTN signals as governed HTN subtypes,
- create new upstream evidence,
- modify Stage 1-14 objects.

It only records which evidence sources are available and whether each semantic
concept is ready for clinical/governance review, has only partial coverage, is
context-only, knowledge-only, or currently lacks sufficient evidence.

Missing evidence always remains UNKNOWN.\n\nVersion 1.1 schema fix:\n- derives the Stage-9 cohort from ac_patient_evidence rather than reading a\n  non-existent ac_patient_match_run.patient_count column.\n"""

from __future__ import annotations

import argparse
import os
import uuid
from typing import Dict, List

import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

SCRIPT_VERSION = "1.1.0"

# Only evidence relationships supported by the current governed evidence inventory.
# No new clinical mapping is invented here.
PROFILE_REQUIREMENTS: Dict[str, List[dict]] = {
    "FGR": [
        {
            "evidence_code": "FGR_FLAG",
            "requirement_role": "PRIMARY",
            "requirement_order": 1,
            "required_for_future_execution": True,
            "interpretation": "PRESENT_ABSENT_UNKNOWN",
            "decision_basis": (
                "Full-cohort upstream governed FGR context flag. "
                "This is the primary candidate evidence for the FGR semantic parent."
            ),
        },
        {
            "evidence_code": "HTN_CONTEXT_FGR_STATUS",
            "requirement_role": "CORROBORATING",
            "requirement_order": 2,
            "required_for_future_execution": False,
            "interpretation": "PRESENT_ABSENT_UNKNOWN",
            "decision_basis": (
                "HTN-context FGR status is corroborating evidence only and has partial cohort coverage."
            ),
        },
        {
            "evidence_code": "FGR_CONFLICT",
            "requirement_role": "CONFLICT_GUARD",
            "requirement_order": 3,
            "required_for_future_execution": False,
            "interpretation": "CONFLICT_IF_PRESENT",
            "decision_basis": (
                "Existing data-quality conflict flag. If present in a future run, "
                "the semantic state must fail closed to CONFLICT."
            ),
        },
    ],
    "PREECLAMPSIA": [
        {
            "evidence_code": "PREECLAMPSIA_SIGNAL",
            "requirement_role": "PRIMARY",
            "requirement_order": 1,
            "required_for_future_execution": True,
            "interpretation": "PRESENT_ABSENT_UNKNOWN",
            "decision_basis": (
                "Deterministic preeclampsia signal from the governed HTN context view. "
                "Coverage is currently limited to the HTN context subset."
            ),
        },
        {
            "evidence_code": "SEVERE_FEATURES_STATUS",
            "requirement_role": "MODIFIER",
            "requirement_order": 2,
            "required_for_future_execution": False,
            "interpretation": "PRESENT_ABSENT_UNKNOWN",
            "decision_basis": (
                "Severe-features status is a modifier/corroborating context and does not independently establish preeclampsia."
            ),
        },
    ],
    "OLIGOHYDRAMNIOS": [
        {
            "evidence_code": "OLIGOHYDRAMNIOS_STATUS",
            "requirement_role": "PRIMARY",
            "requirement_order": 1,
            "required_for_future_execution": True,
            "interpretation": "PRESENT_ABSENT_UNKNOWN",
            "decision_basis": (
                "Governed oligohydramnios context value from the HTN context view. "
                "Coverage is currently limited to that subset."
            ),
        },
    ],
}

# Concept types that should not be treated as patient diagnoses just because the
# ontology contains them.
CONTEXT_ONLY_TYPES = {
    "ELIGIBILITY_TRIGGER",
    "IMAGING_TRIGGER",
    "POPULATION_ELIGIBILITY_CONTEXT",
    "THRESHOLD_TRIGGER",
}
KNOWLEDGE_ONLY_TYPES = {
    "POLICY_CONTEXT",
}


def parse_args():
    p = argparse.ArgumentParser(
        description="Build Stage-15A semantic evidence profile registry."
    )
    p.add_argument("--semantic-run-id", required=True)
    p.add_argument("--patient-match-run-id", required=True)
    p.add_argument("--profile-run-id", default=None)
    p.add_argument(
        "--key-vault-url",
        default=os.getenv("KEYVAULT_URL"),
        required=os.getenv("KEYVAULT_URL") is None,
    )
    p.add_argument(
        "--sql-connection-secret",
        default=os.getenv("AZURE_SQL_CONNECTION_SECRET"),
        required=os.getenv("AZURE_SQL_CONNECTION_SECRET") is None,
    )
    p.add_argument("--managed-identity-client-id", default=os.getenv("AZURE_CLIENT_ID"))
    p.add_argument("--sql-timeout-seconds", type=int, default=1200)
    return p.parse_args()


def connect(args):
    credential = DefaultAzureCredential(
        managed_identity_client_id=args.managed_identity_client_id,
        exclude_interactive_browser_credential=True,
    )
    client = SecretClient(vault_url=args.key_vault_url, credential=credential)
    conn_str = client.get_secret(args.sql_connection_secret).value
    conn = pyodbc.connect(conn_str, autocommit=False)
    conn.timeout = args.sql_timeout_seconds
    return conn


def scalar(cur, sql, *params):
    cur.execute(sql, *params)
    row = cur.fetchone()
    return None if row is None else row[0]


def add_issue(cur, profile_run_id, severity, issue_type, object_key, issue_count, details):
    cur.execute(
        """
        INSERT INTO graph.ac_semantic_evidence_profile_validation_issue
        (
            profile_run_id,severity,issue_type,object_key,issue_count,details
        )
        VALUES (?,?,?,?,?,?);
        """,
        profile_run_id, severity, issue_type, object_key, issue_count, details,
    )


def ensure_schema(cur):
    cur.execute(r"""
IF SCHEMA_ID(N'graph') IS NULL
    EXEC(N'CREATE SCHEMA [graph]');


IF OBJECT_ID(N'graph.ac_semantic_evidence_profile_run', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_profile_run
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        patient_match_run_id UNIQUEIDENTIFIER NOT NULL,

        status VARCHAR(64) NOT NULL,
        current_stage VARCHAR(64) NOT NULL,

        patient_episode_count INT NULL,
        semantic_concept_count INT NULL,
        profile_count INT NULL,
        requirement_count INT NULL,

        ready_for_governance_review_count INT NULL,
        partial_coverage_review_count INT NULL,
        context_only_count INT NULL,
        knowledge_only_count INT NULL,
        insufficient_evidence_count INT NULL,

        execution_eligible_profile_count INT NULL,

        native_node_count INT NULL,
        native_edge_count INT NULL,

        validation_error_count INT NULL,
        validation_warning_count INT NULL,

        script_version VARCHAR(32) NOT NULL,
        started_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        completed_at DATETIME2(3) NULL,
        error_message NVARCHAR(MAX) NULL
    );
END;


IF OBJECT_ID(N'graph.ac_semantic_evidence_profile', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_profile
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        semantic_concept_code VARCHAR(128) NOT NULL,

        semantic_concept_name NVARCHAR(500) NOT NULL,
        semantic_concept_type VARCHAR(96) NOT NULL,

        profile_status VARCHAR(96) NOT NULL,
        coverage_class VARCHAR(64) NOT NULL,

        cohort_episode_count INT NOT NULL,
        primary_evidence_episode_count INT NULL,
        primary_coverage_pct DECIMAL(9,4) NULL,

        positive_state VARCHAR(32) NOT NULL DEFAULT 'PRESENT',
        negative_state VARCHAR(32) NOT NULL DEFAULT 'ABSENT',
        missing_state VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN',
        conflict_state VARCHAR(32) NOT NULL DEFAULT 'CONFLICT',

        absence_policy VARCHAR(96) NOT NULL,
        conflict_policy VARCHAR(96) NOT NULL,

        clinical_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_semantic_evidence_profile
            PRIMARY KEY(profile_run_id, semantic_concept_code)
    );
END;


IF OBJECT_ID(N'graph.ac_semantic_evidence_profile_requirement', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_profile_requirement
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        requirement_id UNIQUEIDENTIFIER NOT NULL,

        semantic_concept_code VARCHAR(128) NOT NULL,

        evidence_code VARCHAR(128) NOT NULL,
        evidence_type VARCHAR(96) NOT NULL,

        requirement_role VARCHAR(64) NOT NULL,
        requirement_order INT NOT NULL,
        required_for_future_execution BIT NOT NULL,

        interpretation VARCHAR(96) NOT NULL,

        source_object SYSNAME NOT NULL,
        source_column SYSNAME NOT NULL,
        source_method VARCHAR(128) NOT NULL,

        evidence_episode_count INT NOT NULL,
        evidence_patient_count INT NOT NULL,
        present_rows INT NOT NULL,
        absent_rows INT NOT NULL,
        unknown_rows INT NOT NULL,
        conflict_rows INT NOT NULL,

        evidence_execution_eligible_rows INT NOT NULL,
        coverage_pct DECIMAL(9,4) NOT NULL,

        requirement_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_semantic_evidence_profile_requirement
            PRIMARY KEY(profile_run_id, requirement_id)
    );

    CREATE UNIQUE INDEX UX_ac_semantic_evidence_profile_requirement
      ON graph.ac_semantic_evidence_profile_requirement
         (profile_run_id, semantic_concept_code, evidence_code, requirement_role);
END;


IF OBJECT_ID(N'graph.ac_semantic_evidence_profile_validation_issue', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_profile_validation_issue
    (
        issue_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        severity VARCHAR(16) NOT NULL,
        issue_type VARCHAR(128) NOT NULL,
        object_key NVARCHAR(512) NULL,
        issue_count INT NULL,
        details NVARCHAR(MAX) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    );
END;


/* Native graph projection */

IF OBJECT_ID(N'graph.ac_semantic_evidence_profile_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_profile_node
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        semantic_concept_code VARCHAR(128) NOT NULL,

        profile_status VARCHAR(96) NOT NULL,
        coverage_class VARCHAR(64) NOT NULL,

        clinical_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_semantic_evidence_profile_node
      ON graph.ac_semantic_evidence_profile_node
         (profile_run_id, semantic_concept_code);
END;


IF OBJECT_ID(N'graph.ac_semantic_evidence_requirement_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_evidence_requirement_node
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        requirement_id UNIQUEIDENTIFIER NOT NULL,

        semantic_concept_code VARCHAR(128) NOT NULL,
        evidence_code VARCHAR(128) NOT NULL,

        requirement_role VARCHAR(64) NOT NULL,
        interpretation VARCHAR(96) NOT NULL,

        coverage_pct DECIMAL(9,4) NOT NULL,

        requirement_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_semantic_evidence_requirement_node
      ON graph.ac_semantic_evidence_requirement_node
         (profile_run_id, requirement_id);
END;


IF OBJECT_ID(N'graph.ac_semantic_has_evidence_profile_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_has_evidence_profile_edge
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        semantic_concept_code VARCHAR(128) NOT NULL,

        profile_status VARCHAR(96) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;


IF OBJECT_ID(N'graph.ac_profile_requires_evidence_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_profile_requires_evidence_edge
    (
        profile_run_id UNIQUEIDENTIFIER NOT NULL,
        requirement_id UNIQUEIDENTIFIER NOT NULL,

        requirement_role VARCHAR(64) NOT NULL,
        required_for_future_execution BIT NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;
""")


def validate_parents(cur, semantic_run_id, patient_match_run_id):
    cur.execute(
        """
        SELECT status, validation_error_count, semantic_parent_count
        FROM graph.ac_semantic_consolidation_run
        WHERE semantic_run_id=?;
        """,
        semantic_run_id,
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"Stage-14C semantic run not found: {semantic_run_id}")

    if row[0] != "SEMANTIC_CONSOLIDATION_READY" or int(row[1] or 0) != 0:
        raise RuntimeError(
            f"Stage-14C is not clean. status={row[0]}, errors={int(row[1] or 0)}"
        )

    if int(row[2] or 0) != 16:
        raise RuntimeError(
            f"Expected 16 Stage-14C semantic parents, found {int(row[2] or 0)}."
        )

    # Stage-9 ac_patient_match_run does not expose a patient_count column
    # in the validated schema. Validate the parent run by existence, then derive
    # cohort size directly from graph.ac_patient_evidence, which is the governed
    # source used by Stage 15A.
    run_exists = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_patient_match_run
            WHERE patient_match_run_id=?;
            """,
            patient_match_run_id,
        )
        or 0
    )

    if run_exists != 1:
        raise RuntimeError(
            f"Expected exactly one Stage-9 patient match run for {patient_match_run_id}; found {run_exists}."
        )

    patient_episode_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM
            (
                SELECT patient_id, pregnancy_episode_key
                FROM graph.ac_patient_evidence
                WHERE patient_match_run_id=?
                GROUP BY patient_id, pregnancy_episode_key
            ) x;
            """,
            patient_match_run_id,
        )
        or 0
    )

    if patient_episode_count == 0:
        raise RuntimeError("No patient evidence rows found for supplied patient-match run.")

    return patient_episode_count


def get_evidence_stats(cur, patient_match_run_id, evidence_code):
    cur.execute(
        """
        WITH e AS
        (
            SELECT *
            FROM graph.ac_patient_evidence
            WHERE patient_match_run_id=?
              AND evidence_code=?
        )
        SELECT
            MAX(evidence_type) AS evidence_type,
            MAX(source_object) AS source_object,
            MAX(source_column) AS source_column,
            MAX(source_method) AS source_method,

            COUNT(*) AS evidence_episode_count,
            COUNT(DISTINCT patient_id) AS patient_count,

            SUM(CASE WHEN evidence_status='PRESENT'  THEN 1 ELSE 0 END) AS present_rows,
            SUM(CASE WHEN evidence_status='ABSENT'   THEN 1 ELSE 0 END) AS absent_rows,
            SUM(CASE WHEN evidence_status='UNKNOWN'  THEN 1 ELSE 0 END) AS unknown_rows,
            SUM(CASE WHEN evidence_status='CONFLICT' THEN 1 ELSE 0 END) AS conflict_rows,

            SUM(CASE WHEN execution_eligible=1 THEN 1 ELSE 0 END)
                AS evidence_execution_eligible_rows
        FROM e;
        """,
        patient_match_run_id,
        evidence_code,
    )
    row = cur.fetchone()
    if row is None or row[0] is None:
        return None

    return {
        "evidence_type": row[0],
        "source_object": row[1],
        "source_column": row[2],
        "source_method": row[3],
        "evidence_episode_count": int(row[4] or 0),
        "patient_count": int(row[5] or 0),
        "present_rows": int(row[6] or 0),
        "absent_rows": int(row[7] or 0),
        "unknown_rows": int(row[8] or 0),
        "conflict_rows": int(row[9] or 0),
        "evidence_execution_eligible_rows": int(row[10] or 0),
    }


def classify_profile(concept_type, primary_stats, cohort_count):
    if primary_stats is not None:
        coverage = primary_stats["evidence_episode_count"] / cohort_count
        if coverage >= 0.95:
            return (
                "READY_FOR_GOVERNANCE_REVIEW",
                "FULL_COHORT",
                (
                    "A governed candidate primary evidence source exists with near-complete "
                    "episode coverage. Stage 15A does not make the concept executable; "
                    "clinical/governance approval is still required."
                ),
            )
        return (
            "PARTIAL_COVERAGE_REVIEW",
            "PARTIAL_SUBCOHORT",
            (
                "A governed candidate primary evidence source exists but does not cover the "
                "full patient cohort. Patients outside the evidence scope must remain UNKNOWN."
            ),
        )

    if concept_type in KNOWLEDGE_ONLY_TYPES:
        return (
            "KNOWLEDGE_ONLY",
            "NO_PATIENT_PROFILE",
            (
                "This semantic parent is policy/knowledge context and is not modeled as a "
                "direct patient condition."
            ),
        )

    if concept_type in CONTEXT_ONLY_TYPES:
        return (
            "CONTEXT_ONLY",
            "EVIDENCE_SOURCE_NOT_AVAILABLE",
            (
                "This semantic parent is an evaluatable trigger/context, but the current "
                "patient evidence inventory does not contain the required governed source."
            ),
        )

    return (
        "INSUFFICIENT_EVIDENCE",
        "EVIDENCE_SOURCE_NOT_AVAILABLE",
        (
            "No governed patient evidence source currently supports this semantic parent. "
            "The concept remains ontology-only and patient state must remain UNKNOWN."
        ),
    )


def build_profiles(
    cur,
    profile_run_id,
    semantic_run_id,
    patient_match_run_id,
    cohort_count,
):
    cur.execute(
        """
        SELECT
            semantic_concept_code,
            semantic_concept_name,
            semantic_concept_type,
            clinical_review_status
        FROM graph.ac_semantic_concept
        WHERE semantic_run_id=?
        ORDER BY semantic_concept_code;
        """,
        semantic_run_id,
    )
    concepts = cur.fetchall()

    if len(concepts) != 16:
        raise RuntimeError(f"Expected 16 semantic concepts, found {len(concepts)}.")

    for concept in concepts:
        code = concept[0]
        name = concept[1]
        concept_type = concept[2]
        clinical_review_status = concept[3]

        configured = PROFILE_REQUIREMENTS.get(code, [])
        primary = next(
            (x for x in configured if x["requirement_role"] == "PRIMARY"),
            None,
        )

        primary_stats = None
        if primary is not None:
            primary_stats = get_evidence_stats(
                cur,
                patient_match_run_id,
                primary["evidence_code"],
            )

        profile_status, coverage_class, basis = classify_profile(
            concept_type,
            primary_stats,
            cohort_count,
        )

        primary_episode_count = (
            primary_stats["evidence_episode_count"]
            if primary_stats is not None
            else None
        )
        primary_coverage_pct = (
            round(primary_episode_count * 100.0 / cohort_count, 4)
            if primary_episode_count is not None
            else None
        )

        cur.execute(
            """
            INSERT INTO graph.ac_semantic_evidence_profile
            (
                profile_run_id,
                semantic_concept_code,
                semantic_concept_name,
                semantic_concept_type,

                profile_status,
                coverage_class,

                cohort_episode_count,
                primary_evidence_episode_count,
                primary_coverage_pct,

                positive_state,
                negative_state,
                missing_state,
                conflict_state,

                absence_policy,
                conflict_policy,

                clinical_review_status,
                execution_eligible,

                decision_method,
                decision_basis
            )
            VALUES
            (
                ?,?,?,?,
                ?,?,
                ?,?,?,
                'PRESENT','ABSENT','UNKNOWN','CONFLICT',
                'EXPLICIT_ABSENT_ONLY_WITHIN_EVIDENCE_SCOPE',
                'FAIL_CLOSED_TO_CONFLICT_WHEN_GOVERNED_CONFLICT_PRESENT',
                ?,
                0,
                'STAGE15A_EXISTING_EVIDENCE_INVENTORY',
                ?
            );
            """,
            profile_run_id,
            code,
            name,
            concept_type,
            profile_status,
            coverage_class,
            cohort_count,
            primary_episode_count,
            primary_coverage_pct,
            clinical_review_status,
            basis,
        )

        for req in configured:
            stats = get_evidence_stats(
                cur,
                patient_match_run_id,
                req["evidence_code"],
            )

            if stats is None:
                add_issue(
                    cur,
                    profile_run_id,
                    "ERROR",
                    "CONFIGURED_EVIDENCE_CODE_NOT_FOUND",
                    req["evidence_code"],
                    1,
                    f"Configured Stage-15A evidence code was not found for semantic concept {code}.",
                )
                continue

            coverage_pct = round(
                stats["evidence_episode_count"] * 100.0 / cohort_count,
                4,
            )

            cur.execute(
                """
                INSERT INTO graph.ac_semantic_evidence_profile_requirement
                (
                    profile_run_id,
                    requirement_id,

                    semantic_concept_code,

                    evidence_code,
                    evidence_type,

                    requirement_role,
                    requirement_order,
                    required_for_future_execution,

                    interpretation,

                    source_object,
                    source_column,
                    source_method,

                    evidence_episode_count,
                    evidence_patient_count,
                    present_rows,
                    absent_rows,
                    unknown_rows,
                    conflict_rows,

                    evidence_execution_eligible_rows,
                    coverage_pct,

                    requirement_review_status,
                    execution_eligible,

                    decision_method,
                    decision_basis
                )
                VALUES
                (
                    ?,NEWID(),
                    ?,
                    ?,?,
                    ?,?,?,
                    ?,
                    ?,?,?,
                    ?,?,?,?,?,?,
                    ?,?,
                    'DESIGN_REVIEWED_PENDING_CLINICAL',
                    0,
                    'STAGE15A_EXISTING_EVIDENCE_INVENTORY',
                    ?
                );
                """,
                profile_run_id,
                code,
                req["evidence_code"],
                stats["evidence_type"],
                req["requirement_role"],
                req["requirement_order"],
                1 if req["required_for_future_execution"] else 0,
                req["interpretation"],
                stats["source_object"],
                stats["source_column"],
                stats["source_method"],
                stats["evidence_episode_count"],
                stats["patient_count"],
                stats["present_rows"],
                stats["absent_rows"],
                stats["unknown_rows"],
                stats["conflict_rows"],
                stats["evidence_execution_eligible_rows"],
                coverage_pct,
                req["decision_basis"],
            )


def validate_relational(cur, profile_run_id):
    profile_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile
            WHERE profile_run_id=?;
            """,
            profile_run_id,
        )
        or 0
    )

    if profile_count != 16:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_PROFILE_COUNT_MISMATCH",
            "graph.ac_semantic_evidence_profile",
            profile_count,
            f"Expected exactly 16 semantic profiles, found {profile_count}.",
        )

    req_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_requirement
            WHERE profile_run_id=?;
            """,
            profile_run_id,
        )
        or 0
    )

    expected_req_count = sum(len(v) for v in PROFILE_REQUIREMENTS.values())
    if req_count != expected_req_count:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_EVIDENCE_REQUIREMENT_COUNT_MISMATCH",
            "graph.ac_semantic_evidence_profile_requirement",
            req_count,
            f"Expected {expected_req_count} governed evidence relationships, found {req_count}.",
        )

    executable_profiles = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile
            WHERE profile_run_id=? AND execution_eligible=1;
            """,
            profile_run_id,
        )
        or 0
    )

    executable_requirements = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_requirement
            WHERE profile_run_id=? AND execution_eligible=1;
            """,
            profile_run_id,
        )
        or 0
    )

    if executable_profiles or executable_requirements:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "STAGE15A_BECAME_EXECUTABLE",
            "graph.ac_semantic_evidence_profile*",
            executable_profiles + executable_requirements,
            "Stage 15A is registry/review only. No new semantic profile or requirement may be executable.",
        )

    # Governance warning, not failure: primary evidence may itself be non-executable.
    nonexec_primary = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_requirement
            WHERE profile_run_id=?
              AND requirement_role='PRIMARY'
              AND evidence_execution_eligible_rows=0;
            """,
            profile_run_id,
        )
        or 0
    )

    if nonexec_primary:
        add_issue(
            cur,
            profile_run_id,
            "WARN",
            "PRIMARY_EVIDENCE_NOT_CURRENTLY_EXECUTION_ELIGIBLE",
            "graph.ac_patient_evidence.execution_eligible",
            nonexec_primary,
            "Candidate primary semantic evidence exists but is not currently execution-eligible. Stage 15B must not execute it without explicit governance approval.",
        )


def build_native_graph(cur, profile_run_id, semantic_run_id):
    cur.execute(
        """
        INSERT INTO graph.ac_semantic_evidence_profile_node
        (
            profile_run_id,
            semantic_concept_code,
            profile_status,
            coverage_class,
            clinical_review_status,
            execution_eligible
        )
        SELECT
            profile_run_id,
            semantic_concept_code,
            profile_status,
            coverage_class,
            clinical_review_status,
            execution_eligible
        FROM graph.ac_semantic_evidence_profile
        WHERE profile_run_id=?;
        """,
        profile_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_semantic_evidence_requirement_node
        (
            profile_run_id,
            requirement_id,
            semantic_concept_code,
            evidence_code,
            requirement_role,
            interpretation,
            coverage_pct,
            requirement_review_status,
            execution_eligible
        )
        SELECT
            profile_run_id,
            requirement_id,
            semantic_concept_code,
            evidence_code,
            requirement_role,
            interpretation,
            coverage_pct,
            requirement_review_status,
            execution_eligible
        FROM graph.ac_semantic_evidence_profile_requirement
        WHERE profile_run_id=?;
        """,
        profile_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_semantic_has_evidence_profile_edge
        (
            $from_id,
            $to_id,
            profile_run_id,
            semantic_concept_code,
            profile_status,
            execution_eligible
        )
        SELECT
            s.$node_id,
            pnode.$node_id,
            ?,
            prof.semantic_concept_code,
            prof.profile_status,
            prof.execution_eligible
        FROM graph.ac_semantic_evidence_profile prof
        JOIN graph.ac_semantic_concept_node s
          ON s.semantic_run_id=?
         AND s.semantic_concept_code=prof.semantic_concept_code
        JOIN graph.ac_semantic_evidence_profile_node pnode
          ON pnode.profile_run_id=prof.profile_run_id
         AND pnode.semantic_concept_code=prof.semantic_concept_code
        WHERE prof.profile_run_id=?;
        """,
        profile_run_id,
        semantic_run_id,
        profile_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_profile_requires_evidence_edge
        (
            $from_id,
            $to_id,
            profile_run_id,
            requirement_id,
            requirement_role,
            required_for_future_execution,
            execution_eligible
        )
        SELECT
            p.$node_id,
            rnode.$node_id,
            ?,
            r.requirement_id,
            r.requirement_role,
            r.required_for_future_execution,
            r.execution_eligible
        FROM graph.ac_semantic_evidence_profile_requirement r
        JOIN graph.ac_semantic_evidence_profile_node p
          ON p.profile_run_id=r.profile_run_id
         AND p.semantic_concept_code=r.semantic_concept_code
        JOIN graph.ac_semantic_evidence_requirement_node rnode
          ON rnode.profile_run_id=r.profile_run_id
         AND rnode.requirement_id=r.requirement_id
        WHERE r.profile_run_id=?;
        """,
        profile_run_id,
        profile_run_id,
    )


def finalize(cur, profile_run_id, cohort_count):
    def count_status(status):
        return int(
            scalar(
                cur,
                """
                SELECT COUNT(*)
                FROM graph.ac_semantic_evidence_profile
                WHERE profile_run_id=? AND profile_status=?;
                """,
                profile_run_id,
                status,
            )
            or 0
        )

    profile_count = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_evidence_profile WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    req_count = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_evidence_profile_requirement WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    ready = count_status("READY_FOR_GOVERNANCE_REVIEW")
    partial = count_status("PARTIAL_COVERAGE_REVIEW")
    context_only = count_status("CONTEXT_ONLY")
    knowledge_only = count_status("KNOWLEDGE_ONLY")
    insufficient = count_status("INSUFFICIENT_EVIDENCE")

    executable_profiles = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile
            WHERE profile_run_id=? AND execution_eligible=1;
            """,
            profile_run_id,
        )
        or 0
    )

    profile_nodes = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_evidence_profile_node WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    req_nodes = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_evidence_requirement_node WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    profile_edges = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_has_evidence_profile_edge WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    req_edges = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_profile_requires_evidence_edge WHERE profile_run_id=?;",
            profile_run_id,
        )
        or 0
    )

    if profile_nodes != profile_count:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_PROFILE_NODE_COUNT_MISMATCH",
            "graph.ac_semantic_evidence_profile_node",
            profile_nodes,
            f"Expected {profile_count} profile nodes, found {profile_nodes}.",
        )

    if req_nodes != req_count:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_REQUIREMENT_NODE_COUNT_MISMATCH",
            "graph.ac_semantic_evidence_requirement_node",
            req_nodes,
            f"Expected {req_count} requirement nodes, found {req_nodes}.",
        )

    if profile_edges != profile_count:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_PROFILE_EDGE_COUNT_MISMATCH",
            "graph.ac_semantic_has_evidence_profile_edge",
            profile_edges,
            f"Expected {profile_count} semantic-to-profile edges, found {profile_edges}.",
        )

    if req_edges != req_count:
        add_issue(
            cur,
            profile_run_id,
            "ERROR",
            "SEMANTIC_REQUIREMENT_EDGE_COUNT_MISMATCH",
            "graph.ac_profile_requires_evidence_edge",
            req_edges,
            f"Expected {req_count} profile-to-requirement edges, found {req_edges}.",
        )

    errors = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_validation_issue
            WHERE profile_run_id=? AND severity='ERROR';
            """,
            profile_run_id,
        )
        or 0
    )

    warnings = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_validation_issue
            WHERE profile_run_id=? AND severity='WARN';
            """,
            profile_run_id,
        )
        or 0
    )

    status = (
        "SEMANTIC_EVIDENCE_PROFILES_READY"
        if errors == 0
        else "SEMANTIC_EVIDENCE_PROFILES_FAILED"
    )

    cur.execute(
        """
        UPDATE graph.ac_semantic_evidence_profile_run
        SET
            status=?,
            current_stage='SEMANTIC_EVIDENCE_PROFILE_REGISTRY_COMPLETE',

            patient_episode_count=?,
            semantic_concept_count=16,
            profile_count=?,
            requirement_count=?,

            ready_for_governance_review_count=?,
            partial_coverage_review_count=?,
            context_only_count=?,
            knowledge_only_count=?,
            insufficient_evidence_count=?,

            execution_eligible_profile_count=?,

            native_node_count=?,
            native_edge_count=?,

            validation_error_count=?,
            validation_warning_count=?,

            completed_at=SYSUTCDATETIME(),
            error_message=CASE
                WHEN ?=0 THEN NULL
                ELSE 'Stage-15A semantic evidence profile validation errors exist.'
            END
        WHERE profile_run_id=?;
        """,
        status,
        cohort_count,
        profile_count,
        req_count,
        ready,
        partial,
        context_only,
        knowledge_only,
        insufficient,
        executable_profiles,
        profile_nodes + req_nodes,
        profile_edges + req_edges,
        errors,
        warnings,
        errors,
        profile_run_id,
    )

    return {
        "status": status,
        "profile_count": profile_count,
        "req_count": req_count,
        "ready": ready,
        "partial": partial,
        "context_only": context_only,
        "knowledge_only": knowledge_only,
        "insufficient": insufficient,
        "executable_profiles": executable_profiles,
        "native_nodes": profile_nodes + req_nodes,
        "native_edges": profile_edges + req_edges,
        "errors": errors,
        "warnings": warnings,
    }


def main():
    args = parse_args()
    uuid.UUID(args.semantic_run_id)
    uuid.UUID(args.patient_match_run_id)

    profile_run_id = args.profile_run_id or str(uuid.uuid4())
    uuid.UUID(profile_run_id)

    conn = connect(args)
    cur = conn.cursor()
    created = False

    try:
        ensure_schema(cur)
        conn.commit()

        cohort_count = validate_parents(
            cur,
            args.semantic_run_id,
            args.patient_match_run_id,
        )

        if scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_evidence_profile_run
            WHERE profile_run_id=?;
            """,
            profile_run_id,
        ):
            raise RuntimeError(
                f"Semantic evidence profile run already exists: {profile_run_id}"
            )

        cur.execute(
            """
            INSERT INTO graph.ac_semantic_evidence_profile_run
            (
                profile_run_id,
                semantic_run_id,
                patient_match_run_id,
                status,
                current_stage,
                script_version
            )
            VALUES
            (?, ?, ?, 'RUNNING', 'INITIALIZED', ?);
            """,
            profile_run_id,
            args.semantic_run_id,
            args.patient_match_run_id,
            SCRIPT_VERSION,
        )
        conn.commit()
        created = True

        build_profiles(
            cur,
            profile_run_id,
            args.semantic_run_id,
            args.patient_match_run_id,
            cohort_count,
        )

        validate_relational(cur, profile_run_id)

        pre_errors = int(
            scalar(
                cur,
                """
                SELECT COUNT(*)
                FROM graph.ac_semantic_evidence_profile_validation_issue
                WHERE profile_run_id=? AND severity='ERROR';
                """,
                profile_run_id,
            )
            or 0
        )

        if pre_errors:
            raise RuntimeError(
                f"Stage-15A relational validation found {pre_errors} ERROR issue(s)."
            )

        build_native_graph(
            cur,
            profile_run_id,
            args.semantic_run_id,
        )

        result = finalize(
            cur,
            profile_run_id,
            cohort_count,
        )

        conn.commit()

        print("PASS: Stage 15A semantic evidence profile registry built.")
        print(f"Semantic run ID:                  {args.semantic_run_id}")
        print(f"Patient match run ID:             {args.patient_match_run_id}")
        print(f"Profile run ID:                   {profile_run_id}")
        print(f"Status:                           {result['status']}")
        print(f"Patient episodes:                 {cohort_count:>8}")
        print(f"Semantic profiles:                {result['profile_count']:>8}")
        print(f"Evidence requirements:            {result['req_count']:>8}")
        print(f"Ready for governance review:      {result['ready']:>8}")
        print(f"Partial coverage review:          {result['partial']:>8}")
        print(f"Context only:                     {result['context_only']:>8}")
        print(f"Knowledge only:                   {result['knowledge_only']:>8}")
        print(f"Insufficient evidence:            {result['insufficient']:>8}")
        print(f"Execution-eligible profiles:      {result['executable_profiles']:>8}")
        print(f"New native nodes:                 {result['native_nodes']:>8}")
        print(f"New native edges:                 {result['native_edges']:>8}")
        print(f"Validation errors:                {result['errors']:>8}")
        print(f"Validation warnings:              {result['warnings']:>8}")
        print("")
        print("Stage 15A does not change any patient care plan.")
        print("Missing evidence remains UNKNOWN.")
        print("No new semantic concept is executable until explicitly approved for Stage 15B.")

        if result["errors"]:
            raise SystemExit(2)

    except Exception as exc:
        conn.rollback()
        if created:
            try:
                cur.execute(
                    """
                    UPDATE graph.ac_semantic_evidence_profile_run
                    SET
                        status='FAILED',
                        current_stage='FAILED',
                        completed_at=SYSUTCDATETIME(),
                        error_message=?
                    WHERE profile_run_id=?;
                    """,
                    str(exc),
                    profile_run_id,
                )
                conn.commit()
            except Exception:
                conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


if __name__ == "__main__":
    main()
