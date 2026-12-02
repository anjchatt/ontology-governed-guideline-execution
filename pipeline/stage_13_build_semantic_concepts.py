#!/usr/bin/env python3
"""
Stage 14C - Semantic parent concept consolidation

Purpose
-------
Complete the remaining Stage-14 ontology consolidation without changing the
validated 424 source-preserving canonical concepts.

Stage 14A identified 37 source-context rows whose canonical_target_hint did not
resolve to an existing canonical-condition node. Those 37 rows represent a much
smaller set of reviewed semantic parent concepts.

This stage:
  1. Creates only the reviewed semantic parent concepts.
  2. Creates one governed source-occurrence -> semantic-parent relationship
     for each unresolved Stage-7 target-hint row.
  3. Preserves source role, semantic type, context state, provenance decision,
     and review status.
  4. Keeps every new semantic parent and relationship execution-ineligible.
  5. Projects the layer into SQL Server native graph nodes/edges.

Safety / governance
-------------------
- No LLM is used.
- No clinical terminology equivalence is invented.
- No source/reference/dds/work/consumption table is modified.
- No existing Stage 1-14A/14B object is modified.
- The existing 424 canonical-condition records remain unchanged.
- Only the explicitly reviewed allow-list below may become semantic parents.
- Any new/unexpected unresolved target hint fails closed.
"""

from __future__ import annotations

import argparse
import os
import uuid
from typing import Dict, Tuple

import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient

SCRIPT_VERSION = "1.0.0"

# Reviewed semantic parents derived from the Stage-7 duplicate/context review.
# These are semantic ontology parents, NOT new executable patient conditions.
SEMANTIC_PARENT_DEFINITIONS: Dict[str, Tuple[str, str]] = {
    "NEURAL_TUBE_DEFECT": (
        "Neural tube defect",
        "FETAL_CONDITION",
    ),
    "PREECLAMPSIA": (
        "Preeclampsia",
        "MATERNAL_CONDITION",
    ),
    "TWIN_ANEMIA_POLYCYTHEMIA_SEQUENCE": (
        "Twin anemia polycythemia sequence",
        "FETAL_CONDITION",
    ),
    "FETAL_HYDROPS": (
        "Fetal hydrops",
        "FETAL_CONDITION",
    ),
    "FGR": (
        "Fetal growth restriction",
        "FETAL_CONDITION",
    ),
    "OLIGOHYDRAMNIOS": (
        "Oligohydramnios",
        "FETAL_CONDITION",
    ),
    "CERVICAL_SHORTENING": (
        "Cervical shortening",
        "CLINICAL_FINDING",
    ),
    "DECREASED_FETAL_MOVEMENT": (
        "Decreased fetal movement",
        "CLINICAL_FINDING",
    ),
    "MAJOR_FETAL_ANOMALY": (
        "Major fetal anomaly",
        "CLINICAL_FINDING",
    ),
    "PLACENTA_PREVIA": (
        "Placenta previa",
        "MATERNAL_CONDITION_STATE_PARENT",
    ),
    "INCREASED_FETAL_ABNORMALITY_RISK": (
        "Increased risk for fetal abnormality",
        "ELIGIBILITY_TRIGGER",
    ),
    "EXCESSIVE_CANNABIS_EXPOSURE_LATE_PREGNANCY": (
        "Excessive cannabis/cannabinoid/THC exposure in later pregnancy",
        "EXPOSURE",
    ),
    "HIGH_RISK_PREGNANCY_CONTEXT": (
        "High risk pregnancy context",
        "POLICY_CONTEXT",
    ),
    "TA_CERVIX_NOT_VISUALIZED": (
        "Transabdominal cervix not visualized",
        "IMAGING_TRIGGER",
    ),
    "SINGLETON_NO_PRIOR_SPONTANEOUS_PTB": (
        "Singleton gestation without prior spontaneous preterm birth",
        "POPULATION_ELIGIBILITY_CONTEXT",
    ),
    "TA_CERVICAL_LENGTH_LE_3_6_CM": (
        "Transabdominal cervical length <=3.6 cm",
        "THRESHOLD_TRIGGER",
    ),
}

EXPECTED_PARENT_COUNT = 16
EXPECTED_RELATIONSHIP_COUNT = 37

# Relationship semantics are based on the already reviewed Stage-7 source role.
ROLE_TO_RELATIONSHIP = {
    "CLINICAL_CONDITION": "CANONICALIZES_TO",
    "CLINICAL_CONDITION_CONTEXT": "CONTEXT_OF",
    "CLINICAL_FINDING": "CANONICALIZES_TO",
    "CLINICAL_STATE": "STATE_OF",
    "ELIGIBILITY_TRIGGER": "CANONICALIZES_TO",
    "EXPOSURE": "CANONICALIZES_TO",
    "GROUP_OR_POLICY_CONTEXT": "CANONICALIZES_TO",
    "HIGH_RISK_TRIGGER": "HIGH_RISK_TRIGGER_FOR",
    "IMAGING_TRIGGER": "CANONICALIZES_TO",
    "POPULATION_ELIGIBILITY_CONTEXT": "CANONICALIZES_TO",
    "PROCEDURE_INDICATION_CONTEXT": "INDICATION_CONTEXT_FOR",
    "PROCEDURE_POLICY_CONTEXT": "POLICY_CONTEXT_FOR",
    "RISK_FACTOR_REFERENCE": "RISK_FACTOR_REFERENCE_FOR",
    "RISK_GROUP_CONDITION_REFERENCE": "RISK_REFERENCE_FOR",
    "SCREENING_TARGET": "SCREENING_TARGET_FOR",
    "THRESHOLD_TRIGGER": "CANONICALIZES_TO",
}


def parse_args():
    p = argparse.ArgumentParser(
        description="Build Stage 14C semantic parent concepts and governed relationships."
    )
    p.add_argument("--ontology-run-id", required=True)
    p.add_argument("--ontology-extension-run-id", required=True)
    p.add_argument("--semantic-run-id", default=None)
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


def add_issue(
    cur,
    semantic_run_id,
    severity,
    issue_type,
    object_key,
    issue_count,
    details,
):
    cur.execute(
        """
        INSERT INTO graph.ac_semantic_consolidation_validation_issue
        (
            semantic_run_id,
            severity,
            issue_type,
            object_key,
            issue_count,
            details
        )
        VALUES (?,?,?,?,?,?);
        """,
        semantic_run_id,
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


IF OBJECT_ID(N'graph.ac_semantic_consolidation_run', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_consolidation_run
    (
        semantic_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,

        ontology_run_id UNIQUEIDENTIFIER NOT NULL,
        ontology_extension_run_id UNIQUEIDENTIFIER NOT NULL,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,

        status VARCHAR(64) NOT NULL,
        current_stage VARCHAR(64) NOT NULL,

        unresolved_target_hint_count INT NULL,
        semantic_parent_count INT NULL,
        source_semantic_relationship_count INT NULL,

        execution_eligible_parent_count INT NULL,
        execution_eligible_relationship_count INT NULL,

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


IF OBJECT_ID(N'graph.ac_semantic_concept', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_concept
    (
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        semantic_concept_code VARCHAR(128) NOT NULL,

        semantic_concept_name NVARCHAR(500) NOT NULL,
        semantic_concept_type VARCHAR(96) NOT NULL,

        concept_scope VARCHAR(64) NOT NULL,
        clinical_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        source_occurrence_count INT NOT NULL,

        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_semantic_concept
            PRIMARY KEY(semantic_run_id, semantic_concept_code)
    );
END;


IF OBJECT_ID(N'graph.ac_source_semantic_relationship', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_source_semantic_relationship
    (
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        relationship_id UNIQUEIDENTIFIER NOT NULL,

        source_condition_key VARCHAR(128) NOT NULL,
        source_concept_code VARCHAR(128) NOT NULL,
        target_semantic_concept_code VARCHAR(128) NOT NULL,

        relationship_type VARCHAR(96) NOT NULL,

        source_condition_name NVARCHAR(1000) NULL,
        semantic_type VARCHAR(96) NULL,
        source_role VARCHAR(96) NOT NULL,

        patient_match_mode VARCHAR(96) NULL,
        context_state VARCHAR(96) NULL,
        canonicalization_action VARCHAR(128) NULL,

        source_review_status VARCHAR(64) NULL,
        relationship_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        decision_method VARCHAR(128) NOT NULL,
        decision_basis NVARCHAR(3000) NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),

        CONSTRAINT PK_ac_source_semantic_relationship
            PRIMARY KEY(semantic_run_id, relationship_id)
    );

    CREATE UNIQUE INDEX UX_ac_source_semantic_relationship
      ON graph.ac_source_semantic_relationship
         (semantic_run_id, source_condition_key, target_semantic_concept_code);
END;


IF OBJECT_ID(N'graph.ac_semantic_consolidation_validation_issue', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_consolidation_validation_issue
    (
        issue_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        severity VARCHAR(16) NOT NULL,
        issue_type VARCHAR(128) NOT NULL,
        object_key NVARCHAR(512) NULL,
        issue_count INT NULL,
        details NVARCHAR(MAX) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    );
END;


/* Native graph projection */

IF OBJECT_ID(N'graph.ac_semantic_concept_node', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_semantic_concept_node
    (
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        semantic_concept_code VARCHAR(128) NOT NULL,

        semantic_concept_name NVARCHAR(500) NOT NULL,
        semantic_concept_type VARCHAR(96) NOT NULL,

        clinical_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS NODE;

    CREATE UNIQUE INDEX UX_ac_semantic_concept_node
      ON graph.ac_semantic_concept_node
         (semantic_run_id, semantic_concept_code);
END;


IF OBJECT_ID(N'graph.ac_source_to_semantic_edge', N'U') IS NULL
BEGIN
    CREATE TABLE graph.ac_source_to_semantic_edge
    (
        semantic_run_id UNIQUEIDENTIFIER NOT NULL,
        relationship_id UNIQUEIDENTIFIER NOT NULL,

        relationship_type VARCHAR(96) NOT NULL,
        source_role VARCHAR(96) NOT NULL,
        context_state VARCHAR(96) NULL,

        relationship_review_status VARCHAR(64) NOT NULL,
        execution_eligible BIT NOT NULL,

        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME()
    ) AS EDGE;
END;
""")


def validate_parent_runs(cur, ontology_run_id, extension_run_id):
    cur.execute(
        """
        SELECT
            baseline_run_id,
            applicability_run_id,
            status,
            validation_error_count
        FROM graph.ac_ontology_run
        WHERE ontology_run_id=?;
        """,
        ontology_run_id,
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(f"Stage 14A ontology run not found: {ontology_run_id}")

    baseline_run_id = str(row[0])
    applicability_run_id = str(row[1])
    ontology_status = row[2]
    ontology_errors = int(row[3] or 0)

    if ontology_status != "EVICORE_ONTOLOGY_READY" or ontology_errors != 0:
        raise RuntimeError(
            f"Stage 14A is not clean. status={ontology_status}, errors={ontology_errors}"
        )

    cur.execute(
        """
        SELECT
            ontology_run_id,
            baseline_run_id,
            status,
            validation_error_count
        FROM graph.ac_ontology_extension_run
        WHERE extension_run_id=?;
        """,
        extension_run_id,
    )
    row = cur.fetchone()
    if row is None:
        raise RuntimeError(
            f"Stage 14B ontology extension run not found: {extension_run_id}"
        )

    if str(row[0]).lower() != ontology_run_id.lower():
        raise RuntimeError("Stage 14B ontology_run_id does not match Stage 14A.")

    if str(row[1]).lower() != baseline_run_id.lower():
        raise RuntimeError("Stage 14B baseline_run_id does not match Stage 14A.")

    extension_status = row[2]
    extension_errors = int(row[3] or 0)

    if extension_status != "ONTOLOGY_EXTENSION_READY" or extension_errors != 0:
        raise RuntimeError(
            f"Stage 14B is not clean. status={extension_status}, errors={extension_errors}"
        )

    return baseline_run_id, applicability_run_id


def get_unresolved_rows(cur, baseline_run_id, applicability_run_id):
    """
    Reproduce the Stage-14A unresolved-target logic.

    A target is unresolved only when the non-empty target hint does NOT resolve
    to exactly one existing canonical-condition code/name.
    """
    cur.execute(
        r"""
WITH candidate AS
(
    SELECT
        r.condition_key,
        r.source_condition_name,
        r.semantic_type,
        r.source_role,
        r.canonical_condition_code,
        r.canonical_target_hint,
        r.patient_match_mode,
        r.context_state,
        r.canonicalization_action,
        r.review_status,
        r.decision_method,
        r.decision_note,

        (
            SELECT COUNT(*)
            FROM graph.ac_canonical_condition t
            WHERE t.run_id=?
              AND
              (
                   UPPER(LTRIM(RTRIM(t.canonical_condition_code)))
                     = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
                OR UPPER(LTRIM(RTRIM(t.canonical_condition_name)))
                     = UPPER(LTRIM(RTRIM(r.canonical_target_hint)))
              )
        ) AS target_match_count

    FROM graph.ac_source_context_role r
    WHERE r.baseline_run_id=?
      AND r.applicability_run_id=?
      AND NULLIF(LTRIM(RTRIM(r.canonical_target_hint)), '') IS NOT NULL
)
SELECT
    condition_key,
    source_condition_name,
    semantic_type,
    source_role,
    canonical_condition_code,
    canonical_target_hint,
    patient_match_mode,
    context_state,
    canonicalization_action,
    review_status,
    decision_method,
    decision_note,
    target_match_count
FROM candidate
WHERE target_match_count<>1
ORDER BY canonical_target_hint, source_role, source_condition_name;
        """,
        baseline_run_id,
        baseline_run_id,
        applicability_run_id,
    )

    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def validate_reviewed_allowlist(cur, semantic_run_id, unresolved_rows):
    hints = {str(r["canonical_target_hint"]).strip() for r in unresolved_rows}
    expected = set(SEMANTIC_PARENT_DEFINITIONS)

    unexpected = sorted(hints - expected)
    missing = sorted(expected - hints)

    if unexpected:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "UNREVIEWED_SEMANTIC_PARENT_HINT",
            "graph.ac_source_context_role.canonical_target_hint",
            len(unexpected),
            "Unexpected unresolved target hints were found and were not materialized: "
            + ", ".join(unexpected),
        )

    if missing:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "EXPECTED_REVIEWED_SEMANTIC_PARENT_MISSING",
            "SEMANTIC_PARENT_DEFINITIONS",
            len(missing),
            "Reviewed semantic parents expected for this validated baseline were missing: "
            + ", ".join(missing),
        )

    unknown_roles = sorted(
        {
            str(r["source_role"]).strip()
            for r in unresolved_rows
            if str(r["source_role"]).strip() not in ROLE_TO_RELATIONSHIP
        }
    )

    if unknown_roles:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "UNREVIEWED_SOURCE_ROLE_FOR_RELATIONSHIP",
            "graph.ac_source_context_role.source_role",
            len(unknown_roles),
            "No governed relationship mapping exists for source role(s): "
            + ", ".join(unknown_roles),
        )

    if len(unresolved_rows) != EXPECTED_RELATIONSHIP_COUNT:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "UNRESOLVED_TARGET_HINT_COUNT_CHANGED",
            "graph.ac_source_context_role",
            len(unresolved_rows),
            f"Validated baseline expected {EXPECTED_RELATIONSHIP_COUNT} unresolved source-context rows; found {len(unresolved_rows)}.",
        )

    if len(hints) != EXPECTED_PARENT_COUNT:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SEMANTIC_PARENT_COUNT_CHANGED",
            "graph.ac_source_context_role.canonical_target_hint",
            len(hints),
            f"Validated baseline expected {EXPECTED_PARENT_COUNT} distinct semantic parents; found {len(hints)}.",
        )


def build_semantic_parents(cur, semantic_run_id, unresolved_rows):
    counts = {}
    for row in unresolved_rows:
        hint = str(row["canonical_target_hint"]).strip()
        counts[hint] = counts.get(hint, 0) + 1

    for code, (name, concept_type) in SEMANTIC_PARENT_DEFINITIONS.items():
        cur.execute(
            """
            INSERT INTO graph.ac_semantic_concept
            (
                semantic_run_id,
                semantic_concept_code,
                semantic_concept_name,
                semantic_concept_type,
                concept_scope,
                clinical_review_status,
                execution_eligible,
                source_occurrence_count,
                decision_method,
                decision_basis
            )
            VALUES
            (
                ?,?,?,?,?,?,?,?,?,
                ?
            );
            """,
            semantic_run_id,
            code,
            name,
            concept_type,
            "GUIDELINE_SEMANTIC_PARENT",
            "DESIGN_REVIEWED_PENDING_CLINICAL",
            0,
            counts.get(code, 0),
            "STAGE7_DUPLICATE_CONTEXT_REVIEW_V1",
            (
                "Semantic parent materialized from reviewed Stage-7 "
                "canonical_target_hint consolidation. It is ontology-only and "
                "remains execution-ineligible pending a governed patient evidence profile "
                "and clinical approval."
            ),
        )


def build_relationships(cur, semantic_run_id, unresolved_rows):
    for row in unresolved_rows:
        hint = str(row["canonical_target_hint"]).strip()
        role = str(row["source_role"]).strip()
        relationship_type = ROLE_TO_RELATIONSHIP[role]

        cur.execute(
            """
            INSERT INTO graph.ac_source_semantic_relationship
            (
                semantic_run_id,
                relationship_id,

                source_condition_key,
                source_concept_code,
                target_semantic_concept_code,

                relationship_type,

                source_condition_name,
                semantic_type,
                source_role,

                patient_match_mode,
                context_state,
                canonicalization_action,

                source_review_status,
                relationship_review_status,
                execution_eligible,

                decision_method,
                decision_basis
            )
            VALUES
            (
                ?,NEWID(),
                ?,?,?,
                ?,
                ?,?,?,
                ?,?,?,
                ?,?,
                0,
                'STAGE7_REVIEWED_ROLE_TO_SEMANTIC_PARENT',
                ?
            );
            """,
            semantic_run_id,
            row["condition_key"],
            row["canonical_condition_code"],
            hint,
            relationship_type,
            row["source_condition_name"],
            row["semantic_type"],
            role,
            row["patient_match_mode"],
            row["context_state"],
            row["canonicalization_action"],
            row["review_status"],
            "DESIGN_REVIEWED_PENDING_CLINICAL",
            (
                f"Stage-7 source role '{role}' maps conservatively to "
                f"relationship '{relationship_type}' for reviewed semantic parent "
                f"'{hint}'. Existing source occurrence and provenance remain distinct. "
                f"Relationship is not patient-executable."
            ),
        )


def validate_relational(
    cur,
    semantic_run_id,
    baseline_run_id,
    unresolved_rows,
):
    parent_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_concept
            WHERE semantic_run_id=?;
            """,
            semantic_run_id,
        )
        or 0
    )

    relationship_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_source_semantic_relationship
            WHERE semantic_run_id=?;
            """,
            semantic_run_id,
        )
        or 0
    )

    if parent_count != EXPECTED_PARENT_COUNT:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SEMANTIC_CONCEPT_COUNT_MISMATCH",
            "graph.ac_semantic_concept",
            parent_count,
            f"Expected {EXPECTED_PARENT_COUNT} semantic parent concepts; found {parent_count}.",
        )

    if relationship_count != len(unresolved_rows):
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SOURCE_SEMANTIC_RELATIONSHIP_COUNT_MISMATCH",
            "graph.ac_source_semantic_relationship",
            relationship_count,
            f"Expected one relationship for every unresolved Stage-7 row. expected={len(unresolved_rows)}, actual={relationship_count}.",
        )

    missing_sources = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_source_semantic_relationship r
            LEFT JOIN graph.ac_canonical_condition_node c
              ON c.run_id=?
             AND c.canonical_condition_code=r.source_concept_code
            WHERE r.semantic_run_id=?
              AND c.canonical_condition_code IS NULL;
            """,
            baseline_run_id,
            semantic_run_id,
        )
        or 0
    )

    if missing_sources:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SOURCE_CANONICAL_NODE_NOT_FOUND",
            "graph.ac_canonical_condition_node",
            missing_sources,
            "One or more source-preserving canonical concepts are missing from the native graph.",
        )

    executable_parents = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_concept
            WHERE semantic_run_id=? AND execution_eligible=1;
            """,
            semantic_run_id,
        )
        or 0
    )

    executable_relationships = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_source_semantic_relationship
            WHERE semantic_run_id=? AND execution_eligible=1;
            """,
            semantic_run_id,
        )
        or 0
    )

    if executable_parents or executable_relationships:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SEMANTIC_LAYER_BECAME_EXECUTABLE",
            "graph.ac_semantic_concept / graph.ac_source_semantic_relationship",
            executable_parents + executable_relationships,
            "Stage 14C is ontology-only. No new semantic parent or relationship may become patient-executable.",
        )

    canonical_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_canonical_condition
            WHERE run_id=?;
            """,
            baseline_run_id,
        )
        or 0
    )

    if canonical_count != 424:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "BASELINE_CANONICAL_COUNT_CHANGED",
            "graph.ac_canonical_condition",
            canonical_count,
            f"Validated baseline requires the original 424 canonical-condition rows. actual={canonical_count}.",
        )


def build_native_graph(cur, semantic_run_id, baseline_run_id):
    cur.execute(
        """
        INSERT INTO graph.ac_semantic_concept_node
        (
            semantic_run_id,
            semantic_concept_code,
            semantic_concept_name,
            semantic_concept_type,
            clinical_review_status,
            execution_eligible
        )
        SELECT
            semantic_run_id,
            semantic_concept_code,
            semantic_concept_name,
            semantic_concept_type,
            clinical_review_status,
            execution_eligible
        FROM graph.ac_semantic_concept
        WHERE semantic_run_id=?;
        """,
        semantic_run_id,
    )

    cur.execute(
        """
        INSERT INTO graph.ac_source_to_semantic_edge
        (
            $from_id,
            $to_id,

            semantic_run_id,
            relationship_id,

            relationship_type,
            source_role,
            context_state,

            relationship_review_status,
            execution_eligible
        )
        SELECT
            src.$node_id,
            tgt.$node_id,

            ?,
            rel.relationship_id,

            rel.relationship_type,
            rel.source_role,
            rel.context_state,

            rel.relationship_review_status,
            rel.execution_eligible

        FROM graph.ac_source_semantic_relationship rel

        JOIN graph.ac_canonical_condition_node src
          ON src.run_id=?
         AND src.canonical_condition_code=rel.source_concept_code

        JOIN graph.ac_semantic_concept_node tgt
          ON tgt.semantic_run_id=rel.semantic_run_id
         AND tgt.semantic_concept_code=rel.target_semantic_concept_code

        WHERE rel.semantic_run_id=?;
        """,
        semantic_run_id,
        baseline_run_id,
        semantic_run_id,
    )


def finalize(
    cur,
    semantic_run_id,
    unresolved_count,
):
    parent_count = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_semantic_concept WHERE semantic_run_id=?;",
            semantic_run_id,
        )
        or 0
    )

    relationship_count = int(
        scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_source_semantic_relationship WHERE semantic_run_id=?;",
            semantic_run_id,
        )
        or 0
    )

    executable_parents = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_concept
            WHERE semantic_run_id=? AND execution_eligible=1;
            """,
            semantic_run_id,
        )
        or 0
    )

    executable_relationships = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_source_semantic_relationship
            WHERE semantic_run_id=? AND execution_eligible=1;
            """,
            semantic_run_id,
        )
        or 0
    )

    node_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_concept_node
            WHERE semantic_run_id=?;
            """,
            semantic_run_id,
        )
        or 0
    )

    edge_count = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_source_to_semantic_edge
            WHERE semantic_run_id=?;
            """,
            semantic_run_id,
        )
        or 0
    )

    if node_count != parent_count:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SEMANTIC_NATIVE_NODE_COUNT_MISMATCH",
            "graph.ac_semantic_concept_node",
            node_count,
            f"Expected {parent_count} semantic nodes, found {node_count}.",
        )

    if edge_count != relationship_count:
        add_issue(
            cur,
            semantic_run_id,
            "ERROR",
            "SEMANTIC_NATIVE_EDGE_COUNT_MISMATCH",
            "graph.ac_source_to_semantic_edge",
            edge_count,
            f"Expected {relationship_count} semantic edges, found {edge_count}.",
        )

    errors = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_consolidation_validation_issue
            WHERE semantic_run_id=? AND severity='ERROR';
            """,
            semantic_run_id,
        )
        or 0
    )

    warnings = int(
        scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_consolidation_validation_issue
            WHERE semantic_run_id=? AND severity='WARN';
            """,
            semantic_run_id,
        )
        or 0
    )

    status = (
        "SEMANTIC_CONSOLIDATION_READY"
        if errors == 0
        else "SEMANTIC_CONSOLIDATION_FAILED"
    )

    cur.execute(
        """
        UPDATE graph.ac_semantic_consolidation_run
        SET
            status=?,
            current_stage='SEMANTIC_PARENT_CONSOLIDATION_COMPLETE',

            unresolved_target_hint_count=?,
            semantic_parent_count=?,
            source_semantic_relationship_count=?,

            execution_eligible_parent_count=?,
            execution_eligible_relationship_count=?,

            native_node_count=?,
            native_edge_count=?,

            validation_error_count=?,
            validation_warning_count=?,

            completed_at=SYSUTCDATETIME(),
            error_message=CASE
                WHEN ?=0 THEN NULL
                ELSE 'Stage-14C semantic consolidation validation errors exist.'
            END
        WHERE semantic_run_id=?;
        """,
        status,
        unresolved_count,
        parent_count,
        relationship_count,
        executable_parents,
        executable_relationships,
        node_count,
        edge_count,
        errors,
        warnings,
        errors,
        semantic_run_id,
    )

    return {
        "status": status,
        "unresolved_count": unresolved_count,
        "parent_count": parent_count,
        "relationship_count": relationship_count,
        "executable_parents": executable_parents,
        "executable_relationships": executable_relationships,
        "node_count": node_count,
        "edge_count": edge_count,
        "errors": errors,
        "warnings": warnings,
    }


def main():
    args = parse_args()

    uuid.UUID(args.ontology_run_id)
    uuid.UUID(args.ontology_extension_run_id)

    semantic_run_id = args.semantic_run_id or str(uuid.uuid4())
    uuid.UUID(semantic_run_id)

    conn = connect(args)
    cur = conn.cursor()
    created = False

    try:
        ensure_schema(cur)
        conn.commit()

        baseline_run_id, applicability_run_id = validate_parent_runs(
            cur,
            args.ontology_run_id,
            args.ontology_extension_run_id,
        )

        if scalar(
            cur,
            """
            SELECT COUNT(*)
            FROM graph.ac_semantic_consolidation_run
            WHERE semantic_run_id=?;
            """,
            semantic_run_id,
        ):
            raise RuntimeError(
                f"Semantic consolidation run already exists: {semantic_run_id}"
            )

        cur.execute(
            """
            INSERT INTO graph.ac_semantic_consolidation_run
            (
                semantic_run_id,
                ontology_run_id,
                ontology_extension_run_id,
                baseline_run_id,
                applicability_run_id,
                status,
                current_stage,
                script_version
            )
            VALUES
            (?,?,?,?,?,'RUNNING','INITIALIZED',?);
            """,
            semantic_run_id,
            args.ontology_run_id,
            args.ontology_extension_run_id,
            baseline_run_id,
            applicability_run_id,
            SCRIPT_VERSION,
        )
        conn.commit()
        created = True

        unresolved_rows = get_unresolved_rows(
            cur,
            baseline_run_id,
            applicability_run_id,
        )

        validate_reviewed_allowlist(
            cur,
            semantic_run_id,
            unresolved_rows,
        )

        pre_errors = int(
            scalar(
                cur,
                """
                SELECT COUNT(*)
                FROM graph.ac_semantic_consolidation_validation_issue
                WHERE semantic_run_id=? AND severity='ERROR';
                """,
                semantic_run_id,
            )
            or 0
        )

        if pre_errors:
            raise RuntimeError(
                f"Stage-14C allow-list validation found {pre_errors} ERROR issue(s)."
            )

        build_semantic_parents(
            cur,
            semantic_run_id,
            unresolved_rows,
        )

        build_relationships(
            cur,
            semantic_run_id,
            unresolved_rows,
        )

        validate_relational(
            cur,
            semantic_run_id,
            baseline_run_id,
            unresolved_rows,
        )

        pre_graph_errors = int(
            scalar(
                cur,
                """
                SELECT COUNT(*)
                FROM graph.ac_semantic_consolidation_validation_issue
                WHERE semantic_run_id=? AND severity='ERROR';
                """,
                semantic_run_id,
            )
            or 0
        )

        if pre_graph_errors:
            raise RuntimeError(
                f"Stage-14C relational validation found {pre_graph_errors} ERROR issue(s)."
            )

        build_native_graph(
            cur,
            semantic_run_id,
            baseline_run_id,
        )

        result = finalize(
            cur,
            semantic_run_id,
            len(unresolved_rows),
        )

        conn.commit()

        print("PASS: Stage 14C semantic parent consolidation built.")
        print(f"Ontology run ID:                 {args.ontology_run_id}")
        print(f"Ontology extension run ID:       {args.ontology_extension_run_id}")
        print(f"Semantic run ID:                 {semantic_run_id}")
        print(f"Baseline run ID:                 {baseline_run_id}")
        print(f"Applicability run ID:            {applicability_run_id}")
        print(f"Status:                          {result['status']}")
        print(f"Unresolved Stage-7 rows:         {result['unresolved_count']:>8}")
        print(f"Semantic parent concepts:        {result['parent_count']:>8}")
        print(f"Source->semantic relationships:  {result['relationship_count']:>8}")
        print(f"Executable semantic parents:     {result['executable_parents']:>8}")
        print(f"Executable relationships:        {result['executable_relationships']:>8}")
        print(f"New native nodes:                {result['node_count']:>8}")
        print(f"New native edges:                {result['edge_count']:>8}")
        print(f"Validation errors:               {result['errors']:>8}")
        print(f"Validation warnings:             {result['warnings']:>8}")
        print("")
        print("Existing 424 canonical conditions were not changed.")
        print("All new semantic concepts/relationships remain non-executable.")
        print("Stage 15 may attach governed patient-evidence profiles to these semantic parents.")

        if result["errors"]:
            raise SystemExit(2)

    except Exception as exc:
        conn.rollback()

        if created:
            try:
                cur.execute(
                    """
                    UPDATE graph.ac_semantic_consolidation_run
                    SET
                        status='FAILED',
                        current_stage='FAILED',
                        completed_at=SYSUTCDATETIME(),
                        error_message=?
                    WHERE semantic_run_id=?;
                    """,
                    str(exc),
                    semantic_run_id,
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
