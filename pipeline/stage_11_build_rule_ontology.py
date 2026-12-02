#!/usr/bin/env python3
"""
Stage 14 - eviCore Ontology Completion

This stage EXTENDS the validated all-condition GraphDB. It does not create a
second ontology and does not modify Stage 1-13 governed objects.

Adds only three missing semantic layers:

1. Concept relationships
   e.g. STATE_OF, CONTEXT_OF, THRESHOLD_FOR, POLICY_CONTEXT_FOR

2. Concept evidence requirements / execution profiles
   Defines whether a canonical concept is currently patient-detectable,
   context-evaluable, knowledge-only, or still requires reviewed profiling.

3. Rule applicability clauses
   Formalizes condition gate, gestational window, timing text, frequency,
   qualifier, reviewed semantic overrides, and candidate exceptions/exclusions.

All outputs are immutable and scoped by ontology_run_id.

No LLM is used.
No writes occur outside graph.ac_* Stage-14 objects.
"""

from __future__ import annotations

import argparse
import os
import uuid
from typing import Optional

import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

SCRIPT_VERSION = "1.0.0"

APPROVED_BASELINE_CODES = (
    "DIABETES_GDM_A1",
    "DIABETES_GDM_A2",
    "DIABETES_PRE_GESTATIONAL",
    "OBESITY_BASELINE",
    "OBESITY_CLASS_I",
    "OBESITY_CLASS_II",
    "OBESITY_CLASS_III",
    "HTN_CHRONIC_NO_MED",
    "HTN_CHRONIC_ON_MED",
    "HTN_GESTATIONAL",
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Complete the governed eviCore ontology in SQL Server GraphDB."
    )
    p.add_argument("--baseline-run-id", required=True)
    p.add_argument("--applicability-run-id", required=True)
    p.add_argument("--ontology-run-id", default=None)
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


def get_connection(args: argparse.Namespace) -> pyodbc.Connection:
    credential = DefaultAzureCredential(
        managed_identity_client_id=args.managed_identity_client_id,
        exclude_interactive_browser_credential=True,
    )
    client = SecretClient(vault_url=args.key_vault_url, credential=credential)
    conn_str = client.get_secret(args.sql_connection_secret).value
    conn = pyodbc.connect(conn_str, autocommit=False)
    conn.timeout = args.sql_timeout_seconds
    return conn


def scalar(cur, sql: str, *params):
    cur.execute(sql, *params)
    row = cur.fetchone()
    return None if row is None else row[0]


def fetchone_dict(cur):
    row = cur.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def add_issue(
    cur,
    ontology_run_id: str,
    severity: str,
    issue_type: str,
    object_key: Optional[str],
    issue_count: Optional[int],
    details: str,
) -> None:
    cur.execute(
        """
        INSERT INTO graph.ac_ontology_validation_issue
        (
            ontology_run_id,severity,issue_type,object_key,issue_count,details
        )
        VALUES (?,?,?,?,?,?);
        """,
        ontology_run_id, severity, issue_type, object_key, issue_count, details,
    )


def ensure_schema(cur) -> None:
    cur.execute(r"""
IF SCHEMA_ID(N'graph') IS NULL
    EXEC(N'CREATE SCHEMA [graph]');


IF OBJECT_ID(N'graph.ac_ontology_run', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_ontology_run
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,

        status VARCHAR(64) NOT NULL,
        current_stage VARCHAR(64) NOT NULL,

        source_concept_count INT NULL,
        concept_profile_count INT NULL,
        explicit_evidence_requirement_count INT NULL,

        concept_relationship_count INT NULL,
        unresolved_relationship_hint_count INT NULL,

        source_rule_count INT NULL,
        applicability_clause_count INT NULL,
        rules_without_clause_count INT NULL,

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


IF OBJECT_ID(N'graph.ac_concept_relationship', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_concept_relationship
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        relationship_id UNIQUEIDENTIFIER NOT NULL,

        source_concept_code VARCHAR(128) NOT NULL,
        target_concept_code VARCHAR(128) NOT NULL,

        relationship_type VARCHAR(96) NOT NULL,
        relationship_direction VARCHAR(32) NOT NULL DEFAULT 'FORWARD',

        source_condition_key VARCHAR(128) NULL,
        source_role VARCHAR(96) NULL,
        semantic_type VARCHAR(96) NULL,
        canonical_target_hint NVARCHAR(500) NULL,

        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,
        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_concept_relationship
            PRIMARY KEY(ontology_run_id, relationship_id)
    );

    CREATE UNIQUE INDEX UX_ac_concept_relationship_business
      ON graph.ac_concept_relationship
         (
             ontology_run_id,
             source_concept_code,
             target_concept_code,
             relationship_type,
             source_condition_key
         );
END;


IF OBJECT_ID(N'graph.ac_concept_evidence_requirement', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_concept_evidence_requirement
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        evidence_requirement_id UNIQUEIDENTIFIER NOT NULL,

        canonical_condition_code VARCHAR(128) NOT NULL,

        requirement_kind VARCHAR(64) NOT NULL,
        execution_profile VARCHAR(64) NOT NULL,

        requirement_group VARCHAR(64) NULL,
        group_logic VARCHAR(16) NULL,
        requirement_order INT NULL,

        evidence_code VARCHAR(128) NULL,
        evidence_type VARCHAR(96) NULL,

        source_object SYSNAME NULL,
        source_column SYSNAME NULL,
        source_method VARCHAR(128) NULL,

        comparison_operator VARCHAR(32) NULL,
        expected_value NVARCHAR(500) NULL,

        numeric_min DECIMAL(18,4) NULL,
        numeric_max DECIMAL(18,4) NULL,
        min_inclusive BIT NULL,
        max_inclusive BIT NULL,
        unit NVARCHAR(64) NULL,

        temporal_scope VARCHAR(96) NULL,

        positive_state VARCHAR(32) NOT NULL DEFAULT 'PRESENT',
        negative_state VARCHAR(32) NOT NULL DEFAULT 'ABSENT',
        missing_state VARCHAR(32) NOT NULL DEFAULT 'UNKNOWN',
        conflict_state VARCHAR(32) NOT NULL DEFAULT 'CONFLICT',

        execution_eligible BIT NOT NULL,

        review_status VARCHAR(64) NOT NULL,
        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_concept_evidence_requirement
            PRIMARY KEY(ontology_run_id, evidence_requirement_id)
    );

    CREATE INDEX IX_ac_concept_evidence_requirement_concept
      ON graph.ac_concept_evidence_requirement
         (
             ontology_run_id,
             canonical_condition_code,
             requirement_kind,
             execution_profile
         );
END;


IF OBJECT_ID(N'graph.ac_rule_applicability_clause', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_rule_applicability_clause
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_clause_id UNIQUEIDENTIFIER NOT NULL,

        rule_key VARCHAR(128) NOT NULL,
        clause_order INT NOT NULL,

        clause_type VARCHAR(96) NOT NULL,
        execution_effect VARCHAR(96) NOT NULL,

        evidence_code VARCHAR(128) NULL,
        comparison_operator VARCHAR(32) NULL,
        expected_value NVARCHAR(500) NULL,

        numeric_min DECIMAL(18,4) NULL,
        numeric_max DECIMAL(18,4) NULL,
        min_inclusive BIT NULL,
        max_inclusive BIT NULL,

        source_field VARCHAR(64) NULL,
        source_text NVARCHAR(MAX) NULL,

        section_id VARCHAR(64) NULL,
        policy_code VARCHAR(128) NULL,
        source_page INT NULL,
        guideline_version NVARCHAR(100) NULL,

        review_status VARCHAR(64) NOT NULL,
        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_rule_applicability_clause
            PRIMARY KEY(ontology_run_id, applicability_clause_id)
    );

    CREATE INDEX IX_ac_rule_applicability_clause_rule
      ON graph.ac_rule_applicability_clause
         (ontology_run_id, rule_key, clause_type, clause_order);
END;


IF OBJECT_ID(N'graph.ac_ontology_validation_issue', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_ontology_validation_issue
    (
        issue_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        severity VARCHAR(16) NOT NULL,
        issue_type VARCHAR(128) NOT NULL,
        object_key NVARCHAR(512) NULL,
        issue_count INT NULL,
        details NVARCHAR(MAX) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    );

    CREATE INDEX IX_ac_ontology_validation_issue
      ON graph.ac_ontology_validation_issue
         (ontology_run_id,severity,issue_type);
END;


/* -------------------------------------------------------------------------
   Native SQL Server Graph projection
   ------------------------------------------------------------------------- */

IF OBJECT_ID(N'graph.ac_evidence_requirement_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_evidence_requirement_node
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        evidence_requirement_id UNIQUEIDENTIFIER NOT NULL,

        canonical_condition_code VARCHAR(128) NOT NULL,
        requirement_kind VARCHAR(64) NOT NULL,
        execution_profile VARCHAR(64) NOT NULL,

        evidence_code VARCHAR(128) NULL,
        evidence_type VARCHAR(96) NULL,

        comparison_operator VARCHAR(32) NULL,
        expected_value NVARCHAR(500) NULL,
        numeric_min DECIMAL(18,4) NULL,
        numeric_max DECIMAL(18,4) NULL,

        execution_eligible BIT NOT NULL,
        review_status VARCHAR(64) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_evidence_requirement_node
      ON graph.ac_evidence_requirement_node
         (ontology_run_id,evidence_requirement_id);
END;


IF OBJECT_ID(N'graph.ac_applicability_clause_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_applicability_clause_node
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_clause_id UNIQUEIDENTIFIER NOT NULL,

        rule_key VARCHAR(128) NOT NULL,
        clause_order INT NOT NULL,

        clause_type VARCHAR(96) NOT NULL,
        execution_effect VARCHAR(96) NOT NULL,
        review_status VARCHAR(64) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_applicability_clause_node
      ON graph.ac_applicability_clause_node
         (ontology_run_id,applicability_clause_id);
END;


IF OBJECT_ID(N'graph.ac_concept_relationship_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_concept_relationship_edge
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        relationship_id UNIQUEIDENTIFIER NOT NULL,
        relationship_type VARCHAR(96) NOT NULL,
        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;


IF OBJECT_ID(N'graph.ac_concept_requires_evidence_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_concept_requires_evidence_edge
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        evidence_requirement_id UNIQUEIDENTIFIER NOT NULL,
        requirement_kind VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;


IF OBJECT_ID(N'graph.ac_rule_has_applicability_clause_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_rule_has_applicability_clause_edge
    (
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_clause_id UNIQUEIDENTIFIER NOT NULL,
        clause_type VARCHAR(96) NOT NULL,
        review_status VARCHAR(64) NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;
""")


def validate_parents(cur, baseline_run_id: str, applicability_run_id: str) -> dict:
    source_concepts = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_canonical_condition
        WHERE run_id=?;
        """,
        baseline_run_id,
    ) or 0)

    source_rules = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_source_rule
        WHERE run_id=?;
        """,
        baseline_run_id,
    ) or 0)

    source_roles = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_source_context_role
        WHERE applicability_run_id=?
          AND baseline_run_id=?;
        """,
        applicability_run_id, baseline_run_id,
    ) or 0)

    unresolved_rules = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_condition_reconciliation
        WHERE run_id=?
          AND resolution_status<>'RESOLVED';
        """,
        baseline_run_id,
    ) or 0)

    if source_concepts == 0:
        raise RuntimeError("No canonical concepts found for the supplied baseline run.")
    if source_rules == 0:
        raise RuntimeError("No source rules found for the supplied baseline run.")
    if source_roles == 0:
        raise RuntimeError("No Stage-7 source-context roles found for the supplied applicability run.")
    if unresolved_rules:
        raise RuntimeError(
            f"Baseline contains {unresolved_rules} unresolved rule-condition relationships."
        )

    return {
        "source_concepts": source_concepts,
        "source_rules": source_rules,
        "source_roles": source_roles,
    }


def build_concept_relationships(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
    applicability_run_id: str,
) -> None:
    """
    Conservative relationship creation.

    We only materialize a relationship when canonical_target_hint resolves to
    exactly one existing canonical concept. The relationship inherits Stage-7
    review status and is NOT execution-eligible unless already clinically approved.
    """
    cur.execute(
        r"""
WITH target_candidates AS
(
    SELECT
        r.condition_key,
        r.canonical_condition_code AS source_concept_code,
        r.source_role,
        r.semantic_type,
        r.canonical_target_hint,
        r.review_status AS source_review_status,

        t.canonical_condition_code AS target_concept_code,

        COUNT(*) OVER
        (
            PARTITION BY r.condition_key
        ) AS target_match_count

    FROM graph.ac_source_context_role r

    JOIN graph.ac_canonical_condition t
      ON t.run_id=?
     AND
     (
          UPPER(LTRIM(RTRIM(t.canonical_condition_code)))
            = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
       OR UPPER(LTRIM(RTRIM(t.canonical_condition_name)))
            = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
     )

    WHERE r.applicability_run_id=?
      AND r.baseline_run_id=?
      AND NULLIF(LTRIM(RTRIM(r.canonical_target_hint)), '') IS NOT NULL
      AND NULLIF(LTRIM(RTRIM(r.canonical_condition_code)), '') IS NOT NULL
)
INSERT INTO graph.ac_concept_relationship
(
    ontology_run_id,
    relationship_id,

    source_concept_code,
    target_concept_code,

    relationship_type,
    relationship_direction,

    source_condition_key,
    source_role,
    semantic_type,
    canonical_target_hint,

    review_status,
    execution_eligible,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),

    source_concept_code,
    target_concept_code,

    CASE
        WHEN source_role='CLINICAL_STATE'
            THEN 'STATE_OF'
        WHEN source_role='THRESHOLD_TRIGGER'
            THEN 'THRESHOLD_FOR'
        WHEN source_role IN ('PROCEDURE_POLICY_CONTEXT','GROUP_OR_POLICY_CONTEXT')
            THEN 'POLICY_CONTEXT_FOR'
        WHEN source_role='CONTEXT_TRIGGER'
            THEN 'CONTEXT_OF'
        ELSE 'RELATED_TO_CANDIDATE'
    END,

    'FORWARD',

    condition_key,
    source_role,
    semantic_type,
    canonical_target_hint,

    CASE
        WHEN source_review_status IN
             ('APPROVED','CLINICALLY_APPROVED','APPROVED_BASELINE')
            THEN source_review_status
        ELSE 'REVIEW_REQUIRED'
    END,

    CASE
        WHEN source_review_status IN
             ('APPROVED','CLINICALLY_APPROVED','APPROVED_BASELINE')
            THEN 1
        ELSE 0
    END,

    'EXACT_CANONICAL_TARGET_HINT_RESOLUTION',

    CONCAT(
        'Stage-7 canonical_target_hint resolved exactly to one canonical concept. ',
        'Relationship type is derived conservatively from source_role. ',
        'No relationship is made execution-eligible without an approved review status.'
    )

FROM target_candidates
WHERE target_match_count=1
  AND source_concept_code<>target_concept_code;
        """,
        baseline_run_id,
        applicability_run_id,
        baseline_run_id,
        ontology_run_id,
    )


def build_execution_profiles(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
    applicability_run_id: str,
) -> None:
    """
    One execution profile per canonical concept.

    The current approved 10 concepts are PATIENT_DETECTABLE.
    Other source contexts are classified conservatively from Stage-7
    patient_match_mode/source_role. This classification does not make them
    executable.
    """
    cur.execute(
        r"""
WITH role_by_concept AS
(
    SELECT
        canonical_condition_code,

        MAX(patient_match_mode) AS patient_match_mode,
        MAX(source_role) AS source_role,
        MAX(review_status) AS source_review_status

    FROM graph.ac_source_context_role

    WHERE applicability_run_id=?
      AND baseline_run_id=?
      AND NULLIF(LTRIM(RTRIM(canonical_condition_code)), '') IS NOT NULL

    GROUP BY canonical_condition_code
)
INSERT INTO graph.ac_concept_evidence_requirement
(
    ontology_run_id,
    evidence_requirement_id,
    canonical_condition_code,

    requirement_kind,
    execution_profile,

    requirement_group,
    group_logic,
    requirement_order,

    evidence_code,
    evidence_type,
    source_object,
    source_column,
    source_method,

    temporal_scope,

    execution_eligible,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    c.canonical_condition_code,

    'EXECUTION_PROFILE',

    CASE
        WHEN c.canonical_condition_code IN
        (
            'DIABETES_GDM_A1',
            'DIABETES_GDM_A2',
            'DIABETES_PRE_GESTATIONAL',
            'OBESITY_BASELINE',
            'OBESITY_CLASS_I',
            'OBESITY_CLASS_II',
            'OBESITY_CLASS_III',
            'HTN_CHRONIC_NO_MED',
            'HTN_CHRONIC_ON_MED',
            'HTN_GESTATIONAL'
        )
            THEN 'PATIENT_DETECTABLE'

        WHEN r.patient_match_mode='EVIDENCE_TRIGGER_ONLY'
          OR r.source_role='THRESHOLD_TRIGGER'
            THEN 'CONTEXT_EVALUATABLE'

        WHEN r.patient_match_mode='NOT_DIRECT_PATIENT_CONDITION'
            THEN 'KNOWLEDGE_ONLY'

        ELSE 'REVIEW_REQUIRED'
    END,

    'PROFILE',
    'ALL',
    0,

    NULL,
    NULL,
    NULL,
    NULL,
    NULL,

    'CURRENT_PREGNANCY_EPISODE',

    CASE
        WHEN c.canonical_condition_code IN
        (
            'DIABETES_GDM_A1',
            'DIABETES_GDM_A2',
            'DIABETES_PRE_GESTATIONAL',
            'OBESITY_BASELINE',
            'OBESITY_CLASS_I',
            'OBESITY_CLASS_II',
            'OBESITY_CLASS_III',
            'HTN_CHRONIC_NO_MED',
            'HTN_CHRONIC_ON_MED',
            'HTN_GESTATIONAL'
        )
            THEN 1
        ELSE 0
    END,

    CASE
        WHEN c.canonical_condition_code IN
        (
            'DIABETES_GDM_A1',
            'DIABETES_GDM_A2',
            'DIABETES_PRE_GESTATIONAL',
            'OBESITY_BASELINE',
            'OBESITY_CLASS_I',
            'OBESITY_CLASS_II',
            'OBESITY_CLASS_III',
            'HTN_CHRONIC_NO_MED',
            'HTN_CHRONIC_ON_MED',
            'HTN_GESTATIONAL'
        )
            THEN 'APPROVED_BASELINE'
        ELSE ISNULL(r.source_review_status,'REVIEW_REQUIRED')
    END,

    'STAGE14_PROFILE_FROM_EXISTING_GOVERNANCE',

    CASE
        WHEN c.canonical_condition_code IN
        (
            'DIABETES_GDM_A1',
            'DIABETES_GDM_A2',
            'DIABETES_PRE_GESTATIONAL',
            'OBESITY_BASELINE',
            'OBESITY_CLASS_I',
            'OBESITY_CLASS_II',
            'OBESITY_CLASS_III',
            'HTN_CHRONIC_NO_MED',
            'HTN_CHRONIC_ON_MED',
            'HTN_GESTATIONAL'
        )
            THEN 'Already validated by the Stage-9 governed patient-match baseline.'

        WHEN r.patient_match_mode='NOT_DIRECT_PATIENT_CONDITION'
            THEN 'Stage-7 classified this source context as not a direct patient condition.'

        WHEN r.patient_match_mode='EVIDENCE_TRIGGER_ONLY'
          OR r.source_role='THRESHOLD_TRIGGER'
            THEN 'Stage-7 indicates this concept is an evidence/context trigger. It requires a reviewed evidence profile before execution.'

        ELSE 'No approved generic patient-detection profile exists yet. Concept remains knowledge/review only.'
    END

FROM graph.ac_canonical_condition c
LEFT JOIN role_by_concept r
  ON r.canonical_condition_code=c.canonical_condition_code

WHERE c.run_id=?;
        """,
        applicability_run_id,
        baseline_run_id,
        ontology_run_id,
        baseline_run_id,
    )


def build_baseline_evidence_requirements(cur, ontology_run_id: str) -> None:
    """
    Explicit requirements for the ten already validated baseline concepts.

    Missing evidence stays UNKNOWN. This is a semantic representation of the
    existing Stage-9 logic, not a new clinical decision.
    """
    rows = [
        # code, group, logic, order, evidence_code, evidence_type, source_object,
        # source_column, source_method, operator, expected, min, max,
        # min_inc, max_inc, unit, temporal_scope, decision_basis
        (
            "DIABETES_GDM_A1", "PRIMARY", "ALL", 1,
            "DIABETES_CATEGORY", "CONDITION_CLASSIFICATION",
            "dds.vw_step4_current", "diabetes_category", "EXACT_GOVERNED_VALUE",
            "EQ_TEXT_CI", "gestational diabetes, diet controlled",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 exact governed diabetes category mapping."
        ),
        (
            "DIABETES_GDM_A2", "PRIMARY", "ANY", 1,
            "DIABETES_CATEGORY", "CONDITION_CLASSIFICATION",
            "dds.vw_step4_current", "diabetes_category", "EXACT_GOVERNED_VALUE",
            "EQ_TEXT_CI", "gestational diabetes in pregnancy, insulin controlled",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 GDM-A2 governed insulin-controlled category."
        ),
        (
            "DIABETES_GDM_A2", "PRIMARY", "ANY", 2,
            "DIABETES_CATEGORY", "CONDITION_CLASSIFICATION",
            "dds.vw_step4_current", "diabetes_category", "EXACT_GOVERNED_VALUE",
            "EQ_TEXT_CI", "gestational diabetes, oral medication",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 GDM-A2 governed oral-medication category."
        ),
        (
            "DIABETES_PRE_GESTATIONAL", "PRIMARY", "ALL", 1,
            "DIABETES_CATEGORY", "CONDITION_CLASSIFICATION",
            "dds.vw_step4_current", "diabetes_category", "EXACT_GOVERNED_VALUE",
            "EQ_TEXT_CI", "pre_existing diabetes",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 exact pre-existing diabetes category."
        ),
        (
            "OBESITY_BASELINE", "PRIMARY", "ALL", 1,
            "BMI_VALUE", "MEASUREMENT",
            "dds.vw_step4_current", "selected_bmi_value", "NUMERIC_MEASUREMENT",
            "RANGE", None,
            30.0, None, True, None, "kg/m2", "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 BMI >=30 obesity baseline."
        ),
        (
            "OBESITY_CLASS_I", "PRIMARY", "ALL", 1,
            "BMI_VALUE", "MEASUREMENT",
            "dds.vw_step4_current", "selected_bmi_value", "NUMERIC_MEASUREMENT",
            "RANGE", None,
            30.0, 35.0, True, False, "kg/m2", "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 BMI >=30 and <35 Class I mapping."
        ),
        (
            "OBESITY_CLASS_II", "PRIMARY", "ALL", 1,
            "BMI_VALUE", "MEASUREMENT",
            "dds.vw_step4_current", "selected_bmi_value", "NUMERIC_MEASUREMENT",
            "RANGE", None,
            35.0, 40.0, True, False, "kg/m2", "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 BMI >=35 and <40 Class II mapping."
        ),
        (
            "OBESITY_CLASS_III", "PRIMARY", "ALL", 1,
            "BMI_VALUE", "MEASUREMENT",
            "dds.vw_step4_current", "selected_bmi_value", "NUMERIC_MEASUREMENT",
            "RANGE", None,
            40.0, None, True, None, "kg/m2", "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 BMI >=40 Class III mapping."
        ),
        (
            "HTN_CHRONIC_NO_MED", "PRIMARY", "ALL", 1,
            "HTN_GOVERNED_CATEGORY_CODE", "GOVERNED_CONDITION_CLASSIFICATION",
            "graph.vw_hypertension_patient_trigger_context_poc",
            "hypertension_category_code", "GOVERNED_HTN_CATEGORY_ONLY",
            "EQ_TEXT_CI", "HTN_CHRONIC_NO_MED",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 execution requires an explicit governed hypertension category; signals alone do not infer subtype."
        ),
        (
            "HTN_CHRONIC_ON_MED", "PRIMARY", "ALL", 1,
            "HTN_GOVERNED_CATEGORY_CODE", "GOVERNED_CONDITION_CLASSIFICATION",
            "graph.vw_hypertension_patient_trigger_context_poc",
            "hypertension_category_code", "GOVERNED_HTN_CATEGORY_ONLY",
            "EQ_TEXT_CI", "HTN_CHRONIC_ON_MED",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 execution requires an explicit governed hypertension category; medication status is not inferred."
        ),
        (
            "HTN_GESTATIONAL", "PRIMARY", "ALL", 1,
            "HTN_GOVERNED_CATEGORY_CODE", "GOVERNED_CONDITION_CLASSIFICATION",
            "graph.vw_hypertension_patient_trigger_context_poc",
            "hypertension_category_code", "GOVERNED_HTN_CATEGORY_ONLY",
            "EQ_TEXT_CI", "HTN_GESTATIONAL",
            None, None, None, None, None, "CURRENT_PREGNANCY_EPISODE",
            "Existing Stage-9 execution requires an explicit governed hypertension category."
        ),
    ]

    for row in rows:
        (
            code, group_name, group_logic, order_no, evidence_code, evidence_type,
            source_object, source_column, source_method, operator, expected_value,
            numeric_min, numeric_max, min_inc, max_inc, unit, temporal_scope,
            basis,
        ) = row

        cur.execute(
            """
            INSERT INTO graph.ac_concept_evidence_requirement
            (
                ontology_run_id,
                evidence_requirement_id,
                canonical_condition_code,

                requirement_kind,
                execution_profile,

                requirement_group,
                group_logic,
                requirement_order,

                evidence_code,
                evidence_type,

                source_object,
                source_column,
                source_method,

                comparison_operator,
                expected_value,

                numeric_min,
                numeric_max,
                min_inclusive,
                max_inclusive,
                unit,

                temporal_scope,

                positive_state,
                negative_state,
                missing_state,
                conflict_state,

                execution_eligible,

                review_status,
                decision_method,
                decision_basis
            )
            VALUES
            (
                ?,NEWID(),?,
                'EVIDENCE_REQUIREMENT','PATIENT_DETECTABLE',
                ?,?,?,
                ?,?,
                ?,?,?,
                ?,?,
                ?,?,?,?,?,
                ?,
                'PRESENT','ABSENT','UNKNOWN','CONFLICT',
                1,
                'APPROVED_BASELINE',
                'EXISTING_STAGE9_PATIENT_MATCH_LOGIC',
                ?
            );
            """,
            ontology_run_id,
            code,
            group_name,
            group_logic,
            order_no,
            evidence_code,
            evidence_type,
            source_object,
            source_column,
            source_method,
            operator,
            expected_value,
            numeric_min,
            numeric_max,
            min_inc,
            max_inc,
            unit,
            temporal_scope,
            basis,
        )


def build_rule_applicability_clauses(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
) -> None:
    """
    Every rule receives a deterministic CONDITION_PRESENT_GATE.

    Structured source fields then become explicit ontology clauses. Free text
    remains preserved and review-gated unless an existing Stage-10A semantic
    policy already reviewed it.
    """

    # 1. Condition gate for every reconciled rule.
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_applicability_clause
(
    ontology_run_id,
    applicability_clause_id,
    rule_key,
    clause_order,

    clause_type,
    execution_effect,

    evidence_code,
    comparison_operator,
    expected_value,

    source_field,
    source_text,

    section_id,
    policy_code,
    source_page,
    guideline_version,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    r.rule_key,
    1,

    'CONDITION_PRESENT_GATE',
    'ALLOW_IF_TRUE',

    CONCAT('CONDITION_STATE:', rec.resolved_condition_key),
    'EQ',
    'PRESENT',

    'resolved_condition_key',
    rec.resolved_condition_key,

    r.section_id,
    r.policy_code,
    r.source_page,
    r.guideline_version,

    'SOURCE_RECONCILED',
    'STAGE2_RULE_CONDITION_RECONCILIATION',
    'Every care rule requires its reconciled condition/context to be applicable before the rule can execute.'

FROM graph.ac_source_rule r
JOIN graph.ac_rule_condition_reconciliation rec
  ON rec.run_id=r.run_id
 AND rec.rule_key=r.rule_key
 AND rec.resolution_status='RESOLVED'

WHERE r.run_id=?;
        """,
        ontology_run_id,
        baseline_run_id,
    )

    # 2. Structured gestational window.
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_applicability_clause
(
    ontology_run_id,
    applicability_clause_id,
    rule_key,
    clause_order,

    clause_type,
    execution_effect,

    comparison_operator,
    numeric_min,
    numeric_max,
    min_inclusive,
    max_inclusive,

    source_field,
    source_text,

    section_id,
    policy_code,
    source_page,
    guideline_version,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    r.rule_key,
    10,

    'GESTATIONAL_WINDOW',

    CASE
        WHEN LOWER(ISNULL(r.timing_text,'')) LIKE '%<%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%>%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≤%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≥%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%sooner%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%earlier%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%after%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%before%'
            THEN 'REVIEW_IF_UNKNOWN'
        ELSE 'ALLOW_IF_IN_WINDOW'
    END,

    'RANGE',
    r.start_week,
    r.end_week,
    1,
    1,

    'start_week/end_week',
    r.timing_text,

    r.section_id,
    r.policy_code,
    r.source_page,
    r.guideline_version,

    CASE
        WHEN LOWER(ISNULL(r.timing_text,'')) LIKE '%<%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%>%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≤%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≥%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%sooner%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%earlier%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%after%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%before%'
            THEN 'REVIEW_REQUIRED'
        ELSE 'SOURCE_STRUCTURED'
    END,

    'SOURCE_NUMERIC_GESTATIONAL_WINDOW',

    CASE
        WHEN LOWER(ISNULL(r.timing_text,'')) LIKE '%<%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%>%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≤%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%≥%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%sooner%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%earlier%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%after%'
          OR LOWER(ISNULL(r.timing_text,'')) LIKE '%before%'
            THEN 'Numeric source window is preserved, but source text contains a strict/contextual boundary and therefore remains review-gated.'
        ELSE 'Numeric source window can be evaluated deterministically when patient gestational age is available.'
    END

FROM graph.ac_source_rule r
WHERE r.run_id=?
  AND (r.start_week IS NOT NULL OR r.end_week IS NOT NULL);
        """,
        ontology_run_id,
        baseline_run_id,
    )

    # 3. Timing text, preserving reviewed Stage-10A semantics where available.
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_applicability_clause
(
    ontology_run_id,
    applicability_clause_id,
    rule_key,
    clause_order,

    clause_type,
    execution_effect,

    source_field,
    source_text,

    section_id,
    policy_code,
    source_page,
    guideline_version,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    r.rule_key,
    20,

    CASE
        WHEN p.semantic_class='NON_BLOCKING_TIMING_PREFERENCE'
            THEN 'TIMING_PREFERENCE'
        WHEN p.semantic_class='GATING_PRIOR_ACTIVITY_STATE'
            THEN 'PRIOR_ACTIVITY_REQUIRED'
        WHEN p.semantic_class='GATING_PRIOR_ACTIVITY_FAILURE'
            THEN 'PRIOR_ACTIVITY_FAILURE'
        WHEN p.semantic_class='GATING_CLINICAL_CONTEXT'
            THEN 'CLINICAL_QUALIFIER'
        ELSE 'TIMING_CONTEXT'
    END,

    CASE
        WHEN p.semantic_class='NON_BLOCKING_TIMING_PREFERENCE'
            THEN 'NON_BLOCKING_CONTEXT'
        WHEN p.semantic_class IN
             ('GATING_PRIOR_ACTIVITY_STATE',
              'GATING_PRIOR_ACTIVITY_FAILURE',
              'GATING_CLINICAL_CONTEXT')
            THEN 'REVIEW_IF_UNKNOWN'
        ELSE 'REVIEW_IF_UNKNOWN'
    END,

    'timing_text',
    r.timing_text,

    r.section_id,
    r.policy_code,
    r.source_page,
    r.guideline_version,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN p.review_status
        ELSE 'REVIEW_REQUIRED'
    END,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN 'STAGE10A_REVIEWED_SEMANTICS'
        ELSE 'SOURCE_TEXT_PRESERVED'
    END,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN p.decision_basis
        ELSE 'Timing text is preserved as an ontology clause but is not converted into executable semantics without review.'
    END

FROM graph.ac_source_rule r
LEFT JOIN
(
    SELECT
        rule_key,
        semantic_class,
        review_status,
        decision_basis,
        ROW_NUMBER() OVER
        (
            PARTITION BY rule_key
            ORDER BY created_at DESC
        ) AS rn
    FROM graph.ac_rule_applicability_semantic_policy
) p
  ON p.rule_key=r.rule_key
 AND p.rn=1

WHERE r.run_id=?
  AND NULLIF(LTRIM(RTRIM(ISNULL(r.timing_text,''))), '') IS NOT NULL;
        """,
        ontology_run_id,
        baseline_run_id,
    )

    # 4. Frequency / cadence.
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_applicability_clause
(
    ontology_run_id,
    applicability_clause_id,
    rule_key,
    clause_order,

    clause_type,
    execution_effect,

    source_field,
    source_text,

    section_id,
    policy_code,
    source_page,
    guideline_version,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    r.rule_key,
    30,

    'FREQUENCY',
    'NON_BLOCKING_SCHEDULE',

    'frequency',
    r.frequency,

    r.section_id,
    r.policy_code,
    r.source_page,
    r.guideline_version,

    'SOURCE_PRESERVED',
    'SOURCE_FREQUENCY_TEXT',
    'Frequency is preserved as schedule semantics and is not used as a patient eligibility gate.'

FROM graph.ac_source_rule r
WHERE r.run_id=?
  AND NULLIF(LTRIM(RTRIM(ISNULL(r.frequency,''))), '') IS NOT NULL;
        """,
        ontology_run_id,
        baseline_run_id,
    )

    # 5. Qualifier / candidate exception-exclusion semantics.
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_applicability_clause
(
    ontology_run_id,
    applicability_clause_id,
    rule_key,
    clause_order,

    clause_type,
    execution_effect,

    source_field,
    source_text,

    section_id,
    policy_code,
    source_page,
    guideline_version,

    review_status,
    decision_method,
    decision_basis
)
SELECT
    ?,
    NEWID(),
    r.rule_key,
    40,

    CASE
        WHEN p.semantic_class='NON_BLOCKING_TIMING_PREFERENCE'
            THEN 'TIMING_PREFERENCE'

        WHEN p.semantic_class='GATING_PRIOR_ACTIVITY_STATE'
            THEN 'PRIOR_ACTIVITY_REQUIRED'

        WHEN p.semantic_class='GATING_PRIOR_ACTIVITY_FAILURE'
            THEN 'PRIOR_ACTIVITY_FAILURE'

        WHEN p.semantic_class='GATING_CLINICAL_CONTEXT'
            THEN 'CLINICAL_QUALIFIER'

        WHEN LOWER(r.qualifier) LIKE '%unless%'
          OR LOWER(r.qualifier) LIKE '%except%'
          OR LOWER(r.qualifier) LIKE '%in absence of%'
          OR LOWER(r.qualifier) LIKE '%absence of%'
            THEN 'EXCEPTION_OR_EXCLUSION_CANDIDATE'

        ELSE 'CLINICAL_QUALIFIER'
    END,

    CASE
        WHEN p.semantic_class='NON_BLOCKING_TIMING_PREFERENCE'
            THEN 'NON_BLOCKING_CONTEXT'
        ELSE 'REVIEW_IF_UNKNOWN'
    END,

    'qualifier',
    r.qualifier,

    r.section_id,
    r.policy_code,
    r.source_page,
    r.guideline_version,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN p.review_status
        ELSE 'REVIEW_REQUIRED'
    END,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN 'STAGE10A_REVIEWED_SEMANTICS'
        WHEN LOWER(r.qualifier) LIKE '%unless%'
          OR LOWER(r.qualifier) LIKE '%except%'
          OR LOWER(r.qualifier) LIKE '%in absence of%'
          OR LOWER(r.qualifier) LIKE '%absence of%'
            THEN 'CONSERVATIVE_TEXT_EXCEPTION_CANDIDATE'
        ELSE 'SOURCE_QUALIFIER_PRESERVED'
    END,

    CASE
        WHEN p.rule_key IS NOT NULL
            THEN p.decision_basis
        WHEN LOWER(r.qualifier) LIKE '%unless%'
          OR LOWER(r.qualifier) LIKE '%except%'
          OR LOWER(r.qualifier) LIKE '%in absence of%'
          OR LOWER(r.qualifier) LIKE '%absence of%'
            THEN 'Source wording may express an exception/exclusion. It is classified only as a candidate and remains review-required.'
        ELSE 'Source qualifier is preserved. No claim is made that the patient satisfies it until an evidence requirement is reviewed.'
    END

FROM graph.ac_source_rule r
LEFT JOIN
(
    SELECT
        rule_key,
        semantic_class,
        review_status,
        decision_basis,
        ROW_NUMBER() OVER
        (
            PARTITION BY rule_key
            ORDER BY created_at DESC
        ) AS rn
    FROM graph.ac_rule_applicability_semantic_policy
) p
  ON p.rule_key=r.rule_key
 AND p.rn=1

WHERE r.run_id=?
  AND NULLIF(LTRIM(RTRIM(ISNULL(r.qualifier,''))), '') IS NOT NULL;
        """,
        ontology_run_id,
        baseline_run_id,
    )


def validate_semantics(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
    applicability_run_id: str,
    expected_concepts: int,
    expected_rules: int,
) -> None:
    profile_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?
          AND requirement_kind='EXECUTION_PROFILE';
        """,
        ontology_run_id,
    ) or 0)

    if profile_count != expected_concepts:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "CONCEPT_EXECUTION_PROFILE_COUNT_MISMATCH",
            "graph.ac_concept_evidence_requirement",
            profile_count,
            f"Expected exactly one execution profile per canonical concept. expected={expected_concepts}, actual={profile_count}.",
        )

    baseline_req_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?
          AND requirement_kind='EVIDENCE_REQUIREMENT'
          AND review_status='APPROVED_BASELINE';
        """,
        ontology_run_id,
    ) or 0)

    if baseline_req_count != 11:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "BASELINE_EVIDENCE_REQUIREMENT_COUNT_MISMATCH",
            "graph.ac_concept_evidence_requirement",
            baseline_req_count,
            "Expected 11 explicit reviewed evidence rows representing the existing 10-condition Stage-9 baseline.",
        )

    covered_rules = int(scalar(
        cur,
        """
        SELECT COUNT(DISTINCT rule_key)
        FROM graph.ac_rule_applicability_clause
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    if covered_rules != expected_rules:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "RULE_APPLICABILITY_CLAUSE_COVERAGE_MISMATCH",
            "graph.ac_rule_applicability_clause",
            covered_rules,
            f"Every source rule must have at least the CONDITION_PRESENT_GATE clause. expected={expected_rules}, actual={covered_rules}.",
        )

    unresolved_hints = int(scalar(
        cur,
        """
        WITH h AS
        (
            SELECT
                r.condition_key,
                r.canonical_target_hint,
                COUNT(t.canonical_condition_code) AS target_count
            FROM graph.ac_source_context_role r
            LEFT JOIN graph.ac_canonical_condition t
              ON t.run_id=?
             AND
             (
                  UPPER(LTRIM(RTRIM(t.canonical_condition_code)))
                    = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
               OR UPPER(LTRIM(RTRIM(t.canonical_condition_name)))
                    = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
             )
            WHERE r.applicability_run_id=?
              AND r.baseline_run_id=?
              AND NULLIF(LTRIM(RTRIM(r.canonical_target_hint)), '') IS NOT NULL
            GROUP BY r.condition_key,r.canonical_target_hint
        )
        SELECT COUNT(*)
        FROM h
        WHERE target_count<>1;
        """,
        baseline_run_id,
        applicability_run_id,
        baseline_run_id,
    ) or 0)

    if unresolved_hints:
        add_issue(
            cur,
            ontology_run_id,
            "WARN",
            "UNRESOLVED_OR_AMBIGUOUS_CANONICAL_TARGET_HINT",
            "graph.ac_source_context_role.canonical_target_hint",
            unresolved_hints,
            "Some Stage-7 target hints do not resolve to exactly one canonical concept. Stage 14 deliberately did not infer those relationships.",
        )

    unreviewed_qualifiers = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_applicability_clause
        WHERE ontology_run_id=?
          AND clause_type IN
              ('CLINICAL_QUALIFIER','EXCEPTION_OR_EXCLUSION_CANDIDATE',
               'PRIOR_ACTIVITY_REQUIRED','PRIOR_ACTIVITY_FAILURE')
          AND review_status='REVIEW_REQUIRED';
        """,
        ontology_run_id,
    ) or 0)

    if unreviewed_qualifiers:
        add_issue(
            cur,
            ontology_run_id,
            "WARN",
            "APPLICABILITY_CLAUSES_PENDING_REVIEW",
            "graph.ac_rule_applicability_clause",
            unreviewed_qualifiers,
            "Free-text applicability clauses are preserved but not execution-enabled until reviewed.",
        )


def build_native_graph(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
) -> None:
    # Nodes.
    cur.execute(
        """
        INSERT INTO graph.ac_evidence_requirement_node
        (
            ontology_run_id,
            evidence_requirement_id,
            canonical_condition_code,
            requirement_kind,
            execution_profile,
            evidence_code,
            evidence_type,
            comparison_operator,
            expected_value,
            numeric_min,
            numeric_max,
            execution_eligible,
            review_status
        )
        SELECT
            ontology_run_id,
            evidence_requirement_id,
            canonical_condition_code,
            requirement_kind,
            execution_profile,
            evidence_code,
            evidence_type,
            comparison_operator,
            expected_value,
            numeric_min,
            numeric_max,
            execution_eligible,
            review_status
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_applicability_clause_node
        (
            ontology_run_id,
            applicability_clause_id,
            rule_key,
            clause_order,
            clause_type,
            execution_effect,
            review_status
        )
        SELECT
            ontology_run_id,
            applicability_clause_id,
            rule_key,
            clause_order,
            clause_type,
            execution_effect,
            review_status
        FROM graph.ac_rule_applicability_clause
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    )

    # Canonical concept -> canonical concept.
    cur.execute(
        """
        INSERT INTO graph.ac_concept_relationship_edge
        (
            $from_id,
            $to_id,
            ontology_run_id,
            relationship_id,
            relationship_type,
            review_status,
            execution_eligible
        )
        SELECT
            src.$node_id,
            tgt.$node_id,
            ?,
            rel.relationship_id,
            rel.relationship_type,
            rel.review_status,
            rel.execution_eligible
        FROM graph.ac_concept_relationship rel
        JOIN graph.ac_canonical_condition_node src
          ON src.run_id=?
         AND src.canonical_condition_code=rel.source_concept_code
        JOIN graph.ac_canonical_condition_node tgt
          ON tgt.run_id=?
         AND tgt.canonical_condition_code=rel.target_concept_code
        WHERE rel.ontology_run_id=?;
        """,
        ontology_run_id,
        baseline_run_id,
        baseline_run_id,
        ontology_run_id,
    )

    # Concept -> evidence requirement.
    cur.execute(
        """
        INSERT INTO graph.ac_concept_requires_evidence_edge
        (
            $from_id,
            $to_id,
            ontology_run_id,
            evidence_requirement_id,
            requirement_kind,
            execution_eligible
        )
        SELECT
            c.$node_id,
            e.$node_id,
            ?,
            r.evidence_requirement_id,
            r.requirement_kind,
            r.execution_eligible
        FROM graph.ac_concept_evidence_requirement r
        JOIN graph.ac_canonical_condition_node c
          ON c.run_id=?
         AND c.canonical_condition_code=r.canonical_condition_code
        JOIN graph.ac_evidence_requirement_node e
          ON e.ontology_run_id=r.ontology_run_id
         AND e.evidence_requirement_id=r.evidence_requirement_id
        WHERE r.ontology_run_id=?;
        """,
        ontology_run_id,
        baseline_run_id,
        ontology_run_id,
    )

    # Rule -> applicability clause.
    cur.execute(
        """
        INSERT INTO graph.ac_rule_has_applicability_clause_edge
        (
            $from_id,
            $to_id,
            ontology_run_id,
            applicability_clause_id,
            clause_type,
            review_status
        )
        SELECT
            r.$node_id,
            c.$node_id,
            ?,
            a.applicability_clause_id,
            a.clause_type,
            a.review_status
        FROM graph.ac_rule_applicability_clause a
        JOIN graph.ac_rule_node r
          ON r.run_id=?
         AND r.rule_key=a.rule_key
        JOIN graph.ac_applicability_clause_node c
          ON c.ontology_run_id=a.ontology_run_id
         AND c.applicability_clause_id=a.applicability_clause_id
        WHERE a.ontology_run_id=?;
        """,
        ontology_run_id,
        baseline_run_id,
        ontology_run_id,
    )


def finalize(
    cur,
    ontology_run_id: str,
    baseline_run_id: str,
    applicability_run_id: str,
    parent_counts: dict,
) -> dict:
    profile_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?
          AND requirement_kind='EXECUTION_PROFILE';
        """,
        ontology_run_id,
    ) or 0)

    explicit_req_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?
          AND requirement_kind='EVIDENCE_REQUIREMENT';
        """,
        ontology_run_id,
    ) or 0)

    relationship_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_relationship
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    clause_count = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_applicability_clause
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    rules_without_clause = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_source_rule r
        WHERE r.run_id=?
          AND NOT EXISTS
          (
              SELECT 1
              FROM graph.ac_rule_applicability_clause c
              WHERE c.ontology_run_id=?
                AND c.rule_key=r.rule_key
          );
        """,
        baseline_run_id,
        ontology_run_id,
    ) or 0)

    unresolved_relationship_hints = int(scalar(
        cur,
        """
        SELECT COALESCE(SUM(issue_count),0)
        FROM graph.ac_ontology_validation_issue
        WHERE ontology_run_id=?
          AND issue_type='UNRESOLVED_OR_AMBIGUOUS_CANONICAL_TARGET_HINT';
        """,
        ontology_run_id,
    ) or 0)

    req_nodes = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_evidence_requirement_node
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    clause_nodes = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_applicability_clause_node
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    relationship_edges = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_relationship_edge
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    evidence_edges = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_concept_requires_evidence_edge
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    clause_edges = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_has_applicability_clause_edge
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    ) or 0)

    if req_nodes != profile_count + explicit_req_count:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "EVIDENCE_REQUIREMENT_NODE_COUNT_MISMATCH",
            "graph.ac_evidence_requirement_node",
            req_nodes,
            f"Expected {profile_count + explicit_req_count} evidence/profile nodes, found {req_nodes}.",
        )

    if clause_nodes != clause_count:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "APPLICABILITY_CLAUSE_NODE_COUNT_MISMATCH",
            "graph.ac_applicability_clause_node",
            clause_nodes,
            f"Expected {clause_count} applicability clause nodes, found {clause_nodes}.",
        )

    if relationship_edges != relationship_count:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "CONCEPT_RELATIONSHIP_EDGE_COUNT_MISMATCH",
            "graph.ac_concept_relationship_edge",
            relationship_edges,
            f"Expected {relationship_count} concept relationship edges, found {relationship_edges}.",
        )

    if evidence_edges != profile_count + explicit_req_count:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "CONCEPT_EVIDENCE_EDGE_COUNT_MISMATCH",
            "graph.ac_concept_requires_evidence_edge",
            evidence_edges,
            f"Expected {profile_count + explicit_req_count} concept-evidence edges, found {evidence_edges}.",
        )

    if clause_edges != clause_count:
        add_issue(
            cur,
            ontology_run_id,
            "ERROR",
            "RULE_CLAUSE_EDGE_COUNT_MISMATCH",
            "graph.ac_rule_has_applicability_clause_edge",
            clause_edges,
            f"Expected {clause_count} rule-clause edges, found {clause_edges}.",
        )

    errors = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_ontology_validation_issue
        WHERE ontology_run_id=? AND severity='ERROR';
        """,
        ontology_run_id,
    ) or 0)

    warnings = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_ontology_validation_issue
        WHERE ontology_run_id=? AND severity='WARN';
        """,
        ontology_run_id,
    ) or 0)

    status = "EVICORE_ONTOLOGY_READY" if errors == 0 else "EVICORE_ONTOLOGY_FAILED"

    cur.execute(
        """
        UPDATE graph.ac_ontology_run
        SET
            status=?,
            current_stage='ONTOLOGY_COMPLETION_COMPLETE',

            source_concept_count=?,
            concept_profile_count=?,
            explicit_evidence_requirement_count=?,

            concept_relationship_count=?,
            unresolved_relationship_hint_count=?,

            source_rule_count=?,
            applicability_clause_count=?,
            rules_without_clause_count=?,

            native_node_count=?,
            native_edge_count=?,

            validation_error_count=?,
            validation_warning_count=?,

            completed_at=SYSUTCDATETIME(),
            error_message=CASE WHEN ?=0 THEN NULL
                               ELSE 'Stage-14 ontology validation errors exist.' END
        WHERE ontology_run_id=?;
        """,
        status,
        parent_counts["source_concepts"],
        profile_count,
        explicit_req_count,
        relationship_count,
        unresolved_relationship_hints,
        parent_counts["source_rules"],
        clause_count,
        rules_without_clause,
        req_nodes + clause_nodes,
        relationship_edges + evidence_edges + clause_edges,
        errors,
        warnings,
        errors,
        ontology_run_id,
    )

    return {
        "status": status,
        "source_concept_count": parent_counts["source_concepts"],
        "profile_count": profile_count,
        "explicit_req_count": explicit_req_count,
        "relationship_count": relationship_count,
        "unresolved_relationship_hints": unresolved_relationship_hints,
        "source_rule_count": parent_counts["source_rules"],
        "clause_count": clause_count,
        "rules_without_clause": rules_without_clause,
        "native_nodes": req_nodes + clause_nodes,
        "native_edges": relationship_edges + evidence_edges + clause_edges,
        "errors": errors,
        "warnings": warnings,
    }


def main() -> None:
    args = parse_args()
    uuid.UUID(args.baseline_run_id)
    uuid.UUID(args.applicability_run_id)

    ontology_run_id = args.ontology_run_id or str(uuid.uuid4())
    uuid.UUID(ontology_run_id)

    conn = get_connection(args)
    cur = conn.cursor()
    created = False

    try:
        ensure_schema(cur)
        conn.commit()

        parents = validate_parents(
            cur,
            args.baseline_run_id,
            args.applicability_run_id,
        )

        if scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_ontology_run
            WHERE ontology_run_id=?;
            """,
            ontology_run_id,
        ):
            raise RuntimeError(
                f"Ontology run already exists: {ontology_run_id}. Governed runs are immutable."
            )

        cur.execute(
            """
            INSERT INTO graph.ac_ontology_run
            (
                ontology_run_id,
                baseline_run_id,
                applicability_run_id,
                status,
                current_stage,
                script_version
            )
            VALUES
            (?, ?, ?, 'RUNNING', 'INITIALIZED', ?);
            """,
            ontology_run_id,
            args.baseline_run_id,
            args.applicability_run_id,
            SCRIPT_VERSION,
        )
        conn.commit()
        created = True

        build_concept_relationships(
            cur,
            ontology_run_id,
            args.baseline_run_id,
            args.applicability_run_id,
        )

        build_execution_profiles(
            cur,
            ontology_run_id,
            args.baseline_run_id,
            args.applicability_run_id,
        )

        build_baseline_evidence_requirements(
            cur,
            ontology_run_id,
        )

        build_rule_applicability_clauses(
            cur,
            ontology_run_id,
            args.baseline_run_id,
        )

        validate_semantics(
            cur,
            ontology_run_id,
            args.baseline_run_id,
            args.applicability_run_id,
            parents["source_concepts"],
            parents["source_rules"],
        )

        pre_errors = int(scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_ontology_validation_issue
            WHERE ontology_run_id=? AND severity='ERROR';
            """,
            ontology_run_id,
        ) or 0)

        if pre_errors:
            raise RuntimeError(
                f"Stage-14 semantic validation found {pre_errors} ERROR issue(s)."
            )

        build_native_graph(
            cur,
            ontology_run_id,
            args.baseline_run_id,
        )

        result = finalize(
            cur,
            ontology_run_id,
            args.baseline_run_id,
            args.applicability_run_id,
            parents,
        )

        conn.commit()

        print("PASS: Stage 14 eviCore ontology completion built in SQL Server GraphDB.")
        print(f"Baseline run ID:         {args.baseline_run_id}")
        print(f"Applicability run ID:    {args.applicability_run_id}")
        print(f"Ontology run ID:         {ontology_run_id}")
        print(f"Status:                  {result['status']}")
        print(f"Canonical concepts:      {result['source_concept_count']:>8}")
        print(f"Execution profiles:      {result['profile_count']:>8}")
        print(f"Explicit evidence reqs:  {result['explicit_req_count']:>8}")
        print(f"Concept relationships:   {result['relationship_count']:>8}")
        print(f"Unresolved target hints: {result['unresolved_relationship_hints']:>8}")
        print(f"Source rules:            {result['source_rule_count']:>8}")
        print(f"Applicability clauses:   {result['clause_count']:>8}")
        print(f"Rules without clauses:   {result['rules_without_clause']:>8}")
        print(f"New native nodes:        {result['native_nodes']:>8}")
        print(f"New native edges:        {result['native_edges']:>8}")
        print(f"Validation errors:       {result['errors']:>8}")
        print(f"Validation warnings:     {result['warnings']:>8}")
        print("Existing Stage 1-13 graph objects were not modified.")
        print("Unreviewed concepts/clauses remain non-executable by design.")

        if result["errors"]:
            raise SystemExit(2)

    except Exception as exc:
        conn.rollback()

        if created:
            try:
                cur.execute(
                    """
                    UPDATE graph.ac_ontology_run
                    SET
                        status='FAILED',
                        current_stage='FAILED',
                        completed_at=SYSUTCDATETIME(),
                        error_message=?
                    WHERE ontology_run_id=?;
                    """,
                    str(exc),
                    ontology_run_id,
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
