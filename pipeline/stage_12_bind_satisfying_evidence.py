#!/usr/bin/env python3
"""
Stage 14B - Standard terminology binding scaffold + satisfying-evidence ontology

Run AFTER 14_complete_evicore_ontology.py succeeds with:
    status = EVICORE_ONTOLOGY_READY

Purpose
-------
This extension adds two pieces intentionally not inferred in Stage 14A:

1. Rule satisfying evidence
   CareRule -> SATISFIED_BY -> EvidenceDefinition

2. External terminology bindings
   Local clinical/action entities -> standard/source vocabulary identifiers

Important safety rules
----------------------
- No LLM is used.
- No SNOMED/LOINC/RxNorm/OMOP mapping is invented.
- Procedure codes already present in the governed eviCore source are preserved.
- CPT versus HCPCS is classified only from simple code shape.
- Diagnosis codes are stored as SOURCE_DIAGNOSIS_CODE candidates unless a
  separately governed terminology load later identifies the code system.
- Existing Stage 1-14A objects are not modified except for creation of new
  graph.ac_* extension objects.
- Writes are limited to graph.ac_* objects.
"""

from __future__ import annotations

import argparse
import os
import uuid

import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

SCRIPT_VERSION = "1.0.0"


def parse_args():
    p = argparse.ArgumentParser(
        description="Add satisfying-evidence and standard terminology binding layers to Stage 14."
    )
    p.add_argument("--ontology-run-id", required=True)
    p.add_argument("--extension-run-id", default=None)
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


def add_issue(cur, extension_run_id, severity, issue_type, object_key, issue_count, details):
    cur.execute(
        """
        INSERT INTO graph.ac_ontology_extension_validation_issue
        (
            extension_run_id,severity,issue_type,object_key,issue_count,details
        )
        VALUES (?,?,?,?,?,?);
        """,
        extension_run_id,
        severity,
        issue_type,
        object_key,
        issue_count,
        details,
    )


def ensure_schema(cur):
    cur.execute(r"""
IF SCHEMA_ID(N'graph') IS NULL
    EXEC(N'CREATE SCHEMA [graph]');


IF OBJECT_ID(N'graph.ac_ontology_extension_run', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_ontology_extension_run
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,

        status VARCHAR(64) NOT NULL,
        current_stage VARCHAR(64) NOT NULL,

        source_rule_count INT NULL,
        satisfying_evidence_count INT NULL,
        satisfying_evidence_executable_count INT NULL,

        external_binding_count INT NULL,
        action_standard_binding_count INT NULL,
        diagnosis_candidate_binding_count INT NULL,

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


IF OBJECT_ID(N'graph.ac_rule_satisfying_evidence', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_rule_satisfying_evidence
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        satisfying_evidence_id UNIQUEIDENTIFIER NOT NULL,

        rule_key VARCHAR(128) NOT NULL,
        activity_key VARCHAR(128) NULL,

        evidence_type VARCHAR(96) NOT NULL,
        code_system VARCHAR(64) NULL,
        codes_json NVARCHAR(MAX) NULL,

        completion_signal VARCHAR(96) NOT NULL,
        temporal_relation VARCHAR(96) NOT NULL,

        start_week DECIMAL(18,4) NULL,
        end_week DECIMAL(18,4) NULL,
        timing_text NVARCHAR(MAX) NULL,
        frequency NVARCHAR(1000) NULL,

        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_rule_satisfying_evidence
            PRIMARY KEY(extension_run_id, satisfying_evidence_id)
    );

    CREATE UNIQUE INDEX UX_ac_rule_satisfying_evidence_rule
      ON graph.ac_rule_satisfying_evidence(extension_run_id, rule_key);
END;


IF OBJECT_ID(N'graph.ac_external_concept_binding', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_external_concept_binding
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        binding_id UNIQUEIDENTIFIER NOT NULL,

        local_entity_type VARCHAR(64) NOT NULL,
        local_entity_code VARCHAR(128) NOT NULL,

        code_system VARCHAR(64) NOT NULL,
        code NVARCHAR(256) NOT NULL,

        display_name NVARCHAR(1000) NULL,
        concept_uri NVARCHAR(2000) NULL,
        vocabulary_version NVARCHAR(128) NULL,

        mapping_relation VARCHAR(64) NOT NULL,
        mapping_method VARCHAR(128) NOT NULL,

        source_object SYSNAME NULL,
        source_field SYSNAME NULL,
        source_record_key VARCHAR(256) NULL,

        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_external_concept_binding
            PRIMARY KEY(extension_run_id, binding_id)
    );

    CREATE UNIQUE INDEX UX_ac_external_concept_binding_business
      ON graph.ac_external_concept_binding
      (
          extension_run_id,
          local_entity_type,
          local_entity_code,
          code_system,
          code
      );
END;


IF OBJECT_ID(N'graph.ac_ontology_extension_validation_issue', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_ontology_extension_validation_issue
    (
        issue_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        severity VARCHAR(16) NOT NULL,
        issue_type VARCHAR(128) NOT NULL,
        object_key NVARCHAR(512) NULL,
        issue_count INT NULL,
        details NVARCHAR(MAX) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    );
END;


/* Native graph objects */

IF OBJECT_ID(N'graph.ac_satisfying_evidence_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_satisfying_evidence_node
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        satisfying_evidence_id UNIQUEIDENTIFIER NOT NULL,

        rule_key VARCHAR(128) NOT NULL,
        activity_key VARCHAR(128) NULL,

        evidence_type VARCHAR(96) NOT NULL,
        completion_signal VARCHAR(96) NOT NULL,
        temporal_relation VARCHAR(96) NOT NULL,

        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_satisfying_evidence_node
      ON graph.ac_satisfying_evidence_node(extension_run_id,satisfying_evidence_id);
END;


IF OBJECT_ID(N'graph.ac_external_concept_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_external_concept_node
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        binding_id UNIQUEIDENTIFIER NOT NULL,

        local_entity_type VARCHAR(64) NOT NULL,
        local_entity_code VARCHAR(128) NOT NULL,

        code_system VARCHAR(64) NOT NULL,
        code NVARCHAR(256) NOT NULL,

        display_name NVARCHAR(1000) NULL,
        concept_uri NVARCHAR(2000) NULL,
        vocabulary_version NVARCHAR(128) NULL,

        mapping_relation VARCHAR(64) NOT NULL,
        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_external_concept_node
      ON graph.ac_external_concept_node(extension_run_id,binding_id);
END;


IF OBJECT_ID(N'graph.ac_rule_satisfied_by_evidence_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_rule_satisfied_by_evidence_edge
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        satisfying_evidence_id UNIQUEIDENTIFIER NOT NULL,
        evidence_type VARCHAR(96) NOT NULL,
        execution_eligible BIT NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;


IF OBJECT_ID(N'graph.ac_activity_bound_to_external_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_activity_bound_to_external_edge
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        binding_id UNIQUEIDENTIFIER NOT NULL,
        code_system VARCHAR(64) NOT NULL,
        mapping_relation VARCHAR(64) NOT NULL,
        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;


IF OBJECT_ID(N'graph.ac_condition_bound_to_external_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_condition_bound_to_external_edge
    (
        extension_run_id UNIQUEIDENTIFIER NOT NULL,
        binding_id UNIQUEIDENTIFIER NOT NULL,
        code_system VARCHAR(64) NOT NULL,
        mapping_relation VARCHAR(64) NOT NULL,
        review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;
""")


def validate_parent(cur, ontology_run_id):
    cur.execute(
        """
        SELECT
            baseline_run_id,
            status,
            validation_error_count
        FROM graph.ac_ontology_run
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"Stage-14A ontology run not found: {ontology_run_id}")

    baseline_run_id = str(row[0])
    status = row[1]
    errors = int(row[2] or 0)

    if status != "EVICORE_ONTOLOGY_READY" or errors != 0:
        raise RuntimeError(
            f"Stage-14A is not clean. status={status}, validation_error_count={errors}"
        )

    return baseline_run_id


def build_satisfying_evidence(cur, extension_run_id, ontology_run_id, baseline_run_id):
    """
    One satisfying-evidence definition per source rule.

    A rule is executable for automated 'done' checking only when the governed
    activity has a valid source code set. Rules without coded activities are
    retained, but review-gated.
    """
    cur.execute(
        r"""
INSERT INTO graph.ac_rule_satisfying_evidence
(
    extension_run_id,
    ontology_run_id,
    satisfying_evidence_id,

    rule_key,
    activity_key,

    evidence_type,
    code_system,
    codes_json,

    completion_signal,
    temporal_relation,

    start_week,
    end_week,
    timing_text,
    frequency,

    review_status,
    execution_eligible,

    decision_method,
    decision_basis
)
SELECT
    ?,
    ?,
    NEWID(),

    r.rule_key,
    r.activity_key,

    'PROCEDURE_COMPLETION',

    CASE
        WHEN a.normalized_cpt_codes_json IS NOT NULL
         AND ISJSON(a.normalized_cpt_codes_json)=1
            THEN 'CPT_HCPCS_CODE_SET'
        ELSE 'ACTIVITY_IDENTITY'
    END,

    a.normalized_cpt_codes_json,

    CASE
        WHEN a.normalized_cpt_codes_json IS NOT NULL
         AND ISJSON(a.normalized_cpt_codes_json)=1
            THEN 'MATCHING_PROCEDURE_EVENT_PRESENT'
        ELSE 'MATCHING_ACTIVITY_EVENT_PRESENT'
    END,

    CASE
        WHEN r.start_week IS NOT NULL OR r.end_week IS NOT NULL
            THEN 'WITHIN_RULE_GESTATIONAL_WINDOW'
        ELSE 'WITHIN_CURRENT_PREGNANCY_EPISODE'
    END,

    r.start_week,
    r.end_week,
    r.timing_text,
    r.frequency,

    CASE
        WHEN a.normalized_cpt_codes_json IS NOT NULL
         AND ISJSON(a.normalized_cpt_codes_json)=1
            THEN 'SOURCE_CODED'
        ELSE 'REVIEW_REQUIRED'
    END,

    CASE
        WHEN a.normalized_cpt_codes_json IS NOT NULL
         AND ISJSON(a.normalized_cpt_codes_json)=1
            THEN 1
        ELSE 0
    END,

    'SOURCE_ACTIVITY_AND_RULE_INTERVAL',

    CASE
        WHEN a.normalized_cpt_codes_json IS NOT NULL
         AND ISJSON(a.normalized_cpt_codes_json)=1
            THEN 'Satisfying evidence is defined from the governed source activity code set and the source rule timing window. No new clinical code was inferred.'
        ELSE 'The source rule has no validated coded activity set. The activity identity is preserved, but automated satisfying-evidence evaluation remains review-gated.'
    END

FROM graph.ac_source_rule r
LEFT JOIN graph.ac_source_activity a
  ON a.run_id=r.run_id
 AND a.activity_key=r.activity_key

WHERE r.run_id=?;
        """,
        extension_run_id,
        ontology_run_id,
        baseline_run_id,
    )


def build_action_bindings(cur, extension_run_id, ontology_run_id, baseline_run_id):
    """
    Preserve procedure codes already present in source activities.

    CPT/HCPCS is classified from simple code shape only:
      - five numeric characters => CPT
      - one letter + four digits => HCPCS
      - anything else => SOURCE_PROCEDURE_CODE and review required

    No descriptions are fetched and no licensed terminology content is copied.
    """
    cur.execute(
        r"""
WITH codes AS
(
    SELECT
        a.activity_key,
        a.canonical_test_name,
        LTRIM(RTRIM(CONVERT(NVARCHAR(256), j.[value]))) AS code
    FROM graph.ac_source_activity a
    CROSS APPLY OPENJSON
    (
        CASE
            WHEN ISJSON(a.normalized_cpt_codes_json)=1
                THEN a.normalized_cpt_codes_json
            ELSE N'[]'
        END
    ) j
    WHERE a.run_id=?
)
INSERT INTO graph.ac_external_concept_binding
(
    extension_run_id,
    ontology_run_id,
    binding_id,

    local_entity_type,
    local_entity_code,

    code_system,
    code,

    display_name,
    concept_uri,
    vocabulary_version,

    mapping_relation,
    mapping_method,

    source_object,
    source_field,
    source_record_key,

    review_status,
    execution_eligible,

    decision_basis
)
SELECT DISTINCT
    ?,
    ?,
    NEWID(),

    'ACTION',
    c.activity_key,

    CASE
        WHEN LEN(c.code)=5
         AND c.code NOT LIKE '%[^0-9]%'
            THEN 'CPT'
        WHEN LEN(c.code)=5
         AND UPPER(SUBSTRING(c.code,1,1)) LIKE '[A-Z]'
         AND SUBSTRING(c.code,2,4) NOT LIKE '%[^0-9]%'
            THEN 'HCPCS'
        ELSE 'SOURCE_PROCEDURE_CODE'
    END,

    c.code,

    c.canonical_test_name,
    NULL,
    NULL,

    'SOURCE_ASSERTED',
    'GOVERNED_SOURCE_ACTIVITY_CODE',

    'graph.ac_source_activity',
    'normalized_cpt_codes_json',
    c.activity_key,

    CASE
        WHEN
        (
            LEN(c.code)=5
            AND c.code NOT LIKE '%[^0-9]%'
        )
        OR
        (
            LEN(c.code)=5
            AND UPPER(SUBSTRING(c.code,1,1)) LIKE '[A-Z]'
            AND SUBSTRING(c.code,2,4) NOT LIKE '%[^0-9]%'
        )
            THEN 'SOURCE_BOUND'
        ELSE 'REVIEW_REQUIRED'
    END,

    CASE
        WHEN
        (
            LEN(c.code)=5
            AND c.code NOT LIKE '%[^0-9]%'
        )
        OR
        (
            LEN(c.code)=5
            AND UPPER(SUBSTRING(c.code,1,1)) LIKE '[A-Z]'
            AND SUBSTRING(c.code,2,4) NOT LIKE '%[^0-9]%'
        )
            THEN 1
        ELSE 0
    END,

    'Procedure identifier was already present in the governed eviCore activity source. Stage 14B preserves the identifier and classifies CPT/HCPCS only from code shape; it does not import terminology descriptions.'

FROM codes c
WHERE NULLIF(c.code,'') IS NOT NULL;
        """,
        baseline_run_id,
        extension_run_id,
        ontology_run_id,
    )


def build_diagnosis_candidates(cur, extension_run_id, ontology_run_id, baseline_run_id):
    """
    Preserve source diagnosis identifiers as non-executable candidates.

    We deliberately do NOT call them ICD-10-CM unless the source later provides
    an explicit code-system assertion or a governed vocabulary mapping approves it.
    """
    cur.execute(
        r"""
WITH diagnosis_codes AS
(
    SELECT
        m.canonical_condition_code,
        c.condition_key,
        LTRIM(RTRIM(CONVERT(NVARCHAR(256), j.[value]))) AS code
    FROM graph.ac_source_condition c
    JOIN graph.ac_condition_canonical_map m
      ON m.run_id=c.run_id
     AND m.condition_key=c.condition_key
    CROSS APPLY OPENJSON
    (
        CASE
            WHEN ISJSON(c.diagnosis_codes_json)=1
                THEN c.diagnosis_codes_json
            ELSE N'[]'
        END
    ) j
    WHERE c.run_id=?
)
INSERT INTO graph.ac_external_concept_binding
(
    extension_run_id,
    ontology_run_id,
    binding_id,

    local_entity_type,
    local_entity_code,

    code_system,
    code,

    display_name,
    concept_uri,
    vocabulary_version,

    mapping_relation,
    mapping_method,

    source_object,
    source_field,
    source_record_key,

    review_status,
    execution_eligible,

    decision_basis
)
SELECT DISTINCT
    ?,
    ?,
    NEWID(),

    'CLINICAL_CONCEPT',
    d.canonical_condition_code,

    'SOURCE_DIAGNOSIS_CODE',
    d.code,

    NULL,
    NULL,
    NULL,

    'SOURCE_ASSOCIATED',
    'SOURCE_DIAGNOSIS_CODE_PRESERVED',

    'graph.ac_source_condition',
    'diagnosis_codes_json',
    d.condition_key,

    'REVIEW_REQUIRED',
    0,

    'The source diagnosis identifier is preserved for terminology resolution. Stage 14B does not infer ICD-10-CM, SNOMED CT, UMLS, or OMOP equivalence from code text alone.'

FROM diagnosis_codes d
WHERE NULLIF(d.code,'') IS NOT NULL;
        """,
        baseline_run_id,
        extension_run_id,
        ontology_run_id,
    )


def validate_relational(cur, extension_run_id, baseline_run_id):
    source_rules = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_source_rule WHERE run_id=?;",
        baseline_run_id,
    ) or 0)

    satisfying = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_satisfying_evidence
        WHERE extension_run_id=?;
        """,
        extension_run_id,
    ) or 0)

    if satisfying != source_rules:
        add_issue(
            cur, extension_run_id, "ERROR",
            "SATISFYING_EVIDENCE_RULE_COVERAGE_MISMATCH",
            "graph.ac_rule_satisfying_evidence",
            satisfying,
            f"Expected one satisfying-evidence definition for every source rule. expected={source_rules}, actual={satisfying}.",
        )

    duplicate_rules = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM
        (
            SELECT rule_key
            FROM graph.ac_rule_satisfying_evidence
            WHERE extension_run_id=?
            GROUP BY rule_key
            HAVING COUNT(*)<>1
        ) d;
        """,
        extension_run_id,
    ) or 0)

    if duplicate_rules:
        add_issue(
            cur, extension_run_id, "ERROR",
            "SATISFYING_EVIDENCE_NOT_ONE_PER_RULE",
            "graph.ac_rule_satisfying_evidence",
            duplicate_rules,
            "Each source rule must have exactly one governed satisfying-evidence definition.",
        )

    unknown_action_codes = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?
          AND local_entity_type='ACTION'
          AND code_system='SOURCE_PROCEDURE_CODE';
        """,
        extension_run_id,
    ) or 0)

    if unknown_action_codes:
        add_issue(
            cur, extension_run_id, "WARN",
            "UNCLASSIFIED_SOURCE_PROCEDURE_CODES",
            "graph.ac_external_concept_binding",
            unknown_action_codes,
            "Some source procedure identifiers were not safely classifiable as CPT or HCPCS by code shape and remain review-required.",
        )

    diagnosis_candidates = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?
          AND local_entity_type='CLINICAL_CONCEPT'
          AND code_system='SOURCE_DIAGNOSIS_CODE';
        """,
        extension_run_id,
    ) or 0)

    if diagnosis_candidates:
        add_issue(
            cur, extension_run_id, "WARN",
            "DIAGNOSIS_CODES_REQUIRE_STANDARD_VOCABULARY_RESOLUTION",
            "graph.ac_external_concept_binding",
            diagnosis_candidates,
            "Source diagnosis codes were preserved but intentionally not asserted as ICD-10-CM/SNOMED/OMOP mappings without an authoritative terminology source.",
        )


def build_native_graph(cur, extension_run_id, ontology_run_id, baseline_run_id):
    cur.execute(
        """
        INSERT INTO graph.ac_satisfying_evidence_node
        (
            extension_run_id,
            ontology_run_id,
            satisfying_evidence_id,
            rule_key,
            activity_key,
            evidence_type,
            completion_signal,
            temporal_relation,
            review_status,
            execution_eligible
        )
        SELECT
            extension_run_id,
            ontology_run_id,
            satisfying_evidence_id,
            rule_key,
            activity_key,
            evidence_type,
            completion_signal,
            temporal_relation,
            review_status,
            execution_eligible
        FROM graph.ac_rule_satisfying_evidence
        WHERE extension_run_id=?;
        """,
        extension_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_external_concept_node
        (
            extension_run_id,
            ontology_run_id,
            binding_id,
            local_entity_type,
            local_entity_code,
            code_system,
            code,
            display_name,
            concept_uri,
            vocabulary_version,
            mapping_relation,
            review_status,
            execution_eligible
        )
        SELECT
            extension_run_id,
            ontology_run_id,
            binding_id,
            local_entity_type,
            local_entity_code,
            code_system,
            code,
            display_name,
            concept_uri,
            vocabulary_version,
            mapping_relation,
            review_status,
            execution_eligible
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?;
        """,
        extension_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_rule_satisfied_by_evidence_edge
        (
            $from_id,
            $to_id,
            extension_run_id,
            satisfying_evidence_id,
            evidence_type,
            execution_eligible
        )
        SELECT
            r.$node_id,
            e.$node_id,
            ?,
            s.satisfying_evidence_id,
            s.evidence_type,
            s.execution_eligible
        FROM graph.ac_rule_satisfying_evidence s
        JOIN graph.ac_rule_node r
          ON r.run_id=?
         AND r.rule_key=s.rule_key
        JOIN graph.ac_satisfying_evidence_node e
          ON e.extension_run_id=s.extension_run_id
         AND e.satisfying_evidence_id=s.satisfying_evidence_id
        WHERE s.extension_run_id=?;
        """,
        extension_run_id,
        baseline_run_id,
        extension_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_activity_bound_to_external_edge
        (
            $from_id,
            $to_id,
            extension_run_id,
            binding_id,
            code_system,
            mapping_relation,
            review_status,
            execution_eligible
        )
        SELECT
            a.$node_id,
            x.$node_id,
            ?,
            b.binding_id,
            b.code_system,
            b.mapping_relation,
            b.review_status,
            b.execution_eligible
        FROM graph.ac_external_concept_binding b
        JOIN graph.ac_activity_node a
          ON a.run_id=?
         AND a.activity_key=b.local_entity_code
        JOIN graph.ac_external_concept_node x
          ON x.extension_run_id=b.extension_run_id
         AND x.binding_id=b.binding_id
        WHERE b.extension_run_id=?
          AND b.local_entity_type='ACTION';
        """,
        extension_run_id,
        baseline_run_id,
        extension_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_condition_bound_to_external_edge
        (
            $from_id,
            $to_id,
            extension_run_id,
            binding_id,
            code_system,
            mapping_relation,
            review_status,
            execution_eligible
        )
        SELECT
            c.$node_id,
            x.$node_id,
            ?,
            b.binding_id,
            b.code_system,
            b.mapping_relation,
            b.review_status,
            b.execution_eligible
        FROM graph.ac_external_concept_binding b
        JOIN graph.ac_canonical_condition_node c
          ON c.run_id=?
         AND c.canonical_condition_code=b.local_entity_code
        JOIN graph.ac_external_concept_node x
          ON x.extension_run_id=b.extension_run_id
         AND x.binding_id=b.binding_id
        WHERE b.extension_run_id=?
          AND b.local_entity_type='CLINICAL_CONCEPT';
        """,
        extension_run_id,
        baseline_run_id,
        extension_run_id,
    )


def finalize(cur, extension_run_id, baseline_run_id):
    source_rules = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_source_rule WHERE run_id=?;",
        baseline_run_id,
    ) or 0)

    satisfying = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_rule_satisfying_evidence WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    satisfying_exec = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_rule_satisfying_evidence
        WHERE extension_run_id=? AND execution_eligible=1;
        """,
        extension_run_id,
    ) or 0)

    bindings = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_external_concept_binding WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    action_bindings = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?
          AND local_entity_type='ACTION'
          AND code_system IN ('CPT','HCPCS');
        """,
        extension_run_id,
    ) or 0)

    diagnosis_candidates = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?
          AND local_entity_type='CLINICAL_CONCEPT'
          AND code_system='SOURCE_DIAGNOSIS_CODE';
        """,
        extension_run_id,
    ) or 0)

    satisfying_nodes = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_satisfying_evidence_node WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    external_nodes = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_external_concept_node WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    rule_edges = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_rule_satisfied_by_evidence_edge WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    action_edges = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_activity_bound_to_external_edge WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    condition_edges = int(scalar(
        cur,
        "SELECT COUNT(*) FROM graph.ac_condition_bound_to_external_edge WHERE extension_run_id=?;",
        extension_run_id,
    ) or 0)

    if satisfying_nodes != satisfying:
        add_issue(
            cur, extension_run_id, "ERROR",
            "SATISFYING_EVIDENCE_NODE_COUNT_MISMATCH",
            "graph.ac_satisfying_evidence_node",
            satisfying_nodes,
            f"Expected {satisfying} satisfying-evidence nodes, found {satisfying_nodes}.",
        )

    if external_nodes != bindings:
        add_issue(
            cur, extension_run_id, "ERROR",
            "EXTERNAL_BINDING_NODE_COUNT_MISMATCH",
            "graph.ac_external_concept_node",
            external_nodes,
            f"Expected {bindings} external-concept nodes, found {external_nodes}.",
        )

    if rule_edges != satisfying:
        add_issue(
            cur, extension_run_id, "ERROR",
            "RULE_SATISFYING_EVIDENCE_EDGE_COUNT_MISMATCH",
            "graph.ac_rule_satisfied_by_evidence_edge",
            rule_edges,
            f"Expected {satisfying} rule-to-satisfying-evidence edges, found {rule_edges}.",
        )

    if action_edges + condition_edges != bindings:
        add_issue(
            cur, extension_run_id, "ERROR",
            "EXTERNAL_BINDING_EDGE_COUNT_MISMATCH",
            "graph.ac_*_bound_to_external_edge",
            action_edges + condition_edges,
            f"Expected one local-entity binding edge per external binding. expected={bindings}, actual={action_edges + condition_edges}.",
        )

    errors = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_ontology_extension_validation_issue
        WHERE extension_run_id=? AND severity='ERROR';
        """,
        extension_run_id,
    ) or 0)

    warnings = int(scalar(
        cur,
        """
        SELECT COUNT(*)
        FROM graph.ac_ontology_extension_validation_issue
        WHERE extension_run_id=? AND severity='WARN';
        """,
        extension_run_id,
    ) or 0)

    status = "ONTOLOGY_EXTENSION_READY" if errors == 0 else "ONTOLOGY_EXTENSION_FAILED"

    cur.execute(
        """
        UPDATE graph.ac_ontology_extension_run
        SET
            status=?,
            current_stage='STANDARD_BINDING_AND_SATISFYING_EVIDENCE_COMPLETE',

            source_rule_count=?,
            satisfying_evidence_count=?,
            satisfying_evidence_executable_count=?,

            external_binding_count=?,
            action_standard_binding_count=?,
            diagnosis_candidate_binding_count=?,

            native_node_count=?,
            native_edge_count=?,

            validation_error_count=?,
            validation_warning_count=?,

            completed_at=SYSUTCDATETIME(),
            error_message=CASE
                WHEN ?=0 THEN NULL
                ELSE 'Stage-14B ontology extension validation errors exist.'
            END
        WHERE extension_run_id=?;
        """,
        status,
        source_rules,
        satisfying,
        satisfying_exec,
        bindings,
        action_bindings,
        diagnosis_candidates,
        satisfying_nodes + external_nodes,
        rule_edges + action_edges + condition_edges,
        errors,
        warnings,
        errors,
        extension_run_id,
    )

    return {
        "status": status,
        "source_rules": source_rules,
        "satisfying": satisfying,
        "satisfying_exec": satisfying_exec,
        "bindings": bindings,
        "action_bindings": action_bindings,
        "diagnosis_candidates": diagnosis_candidates,
        "native_nodes": satisfying_nodes + external_nodes,
        "native_edges": rule_edges + action_edges + condition_edges,
        "errors": errors,
        "warnings": warnings,
    }


def main():
    args = parse_args()
    uuid.UUID(args.ontology_run_id)

    extension_run_id = args.extension_run_id or str(uuid.uuid4())
    uuid.UUID(extension_run_id)

    conn = connect(args)
    cur = conn.cursor()
    created = False

    try:
        ensure_schema(cur)
        conn.commit()

        baseline_run_id = validate_parent(cur, args.ontology_run_id)

        if scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_ontology_extension_run WHERE extension_run_id=?;",
            extension_run_id,
        ):
            raise RuntimeError(
                f"Ontology extension run already exists: {extension_run_id}"
            )

        cur.execute(
            """
            INSERT INTO graph.ac_ontology_extension_run
            (
                extension_run_id,
                ontology_run_id,
                baseline_run_id,
                status,
                current_stage,
                script_version
            )
            VALUES
            (?, ?, ?, 'RUNNING', 'INITIALIZED', ?);
            """,
            extension_run_id,
            args.ontology_run_id,
            baseline_run_id,
            SCRIPT_VERSION,
        )
        conn.commit()
        created = True

        build_satisfying_evidence(
            cur, extension_run_id, args.ontology_run_id, baseline_run_id
        )

        build_action_bindings(
            cur, extension_run_id, args.ontology_run_id, baseline_run_id
        )

        build_diagnosis_candidates(
            cur, extension_run_id, args.ontology_run_id, baseline_run_id
        )

        validate_relational(cur, extension_run_id, baseline_run_id)

        pre_errors = int(scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_ontology_extension_validation_issue
            WHERE extension_run_id=? AND severity='ERROR';
            """,
            extension_run_id,
        ) or 0)

        if pre_errors:
            raise RuntimeError(
                f"Stage-14B relational validation found {pre_errors} ERROR issue(s)."
            )

        build_native_graph(
            cur, extension_run_id, args.ontology_run_id, baseline_run_id
        )

        result = finalize(cur, extension_run_id, baseline_run_id)
        conn.commit()

        print("PASS: Stage 14B standard-binding scaffold and satisfying-evidence ontology built.")
        print(f"Ontology run ID:             {args.ontology_run_id}")
        print(f"Extension run ID:            {extension_run_id}")
        print(f"Baseline run ID:             {baseline_run_id}")
        print(f"Status:                      {result['status']}")
        print(f"Source rules:                {result['source_rules']:>8}")
        print(f"Satisfying-evidence rows:    {result['satisfying']:>8}")
        print(f"Executable satisfying rows:  {result['satisfying_exec']:>8}")
        print(f"External bindings:           {result['bindings']:>8}")
        print(f"CPT/HCPCS action bindings:   {result['action_bindings']:>8}")
        print(f"Diagnosis mapping candidates:{result['diagnosis_candidates']:>8}")
        print(f"New native nodes:            {result['native_nodes']:>8}")
        print(f"New native edges:            {result['native_edges']:>8}")
        print(f"Validation errors:           {result['errors']:>8}")
        print(f"Validation warnings:         {result['warnings']:>8}")
        print("")
        print("No SNOMED/LOINC/RxNorm/OMOP equivalence was invented.")
        print("Source diagnosis codes remain review-required terminology candidates.")
        print("Existing Stage 1-14A objects were not modified.")

        if result["errors"]:
            raise SystemExit(2)

    except Exception as exc:
        conn.rollback()
        if created:
            try:
                cur.execute(
                    """
                    UPDATE graph.ac_ontology_extension_run
                    SET
                        status='FAILED',
                        current_stage='FAILED',
                        completed_at=SYSUTCDATETIME(),
                        error_message=?
                    WHERE extension_run_id=?;
                    """,
                    str(exc),
                    extension_run_id,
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
