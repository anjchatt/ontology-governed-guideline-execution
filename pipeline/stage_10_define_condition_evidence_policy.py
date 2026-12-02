#!/usr/bin/env python3
"""Phase 2 / Stage 8: build governed condition-state and coexistence policy in SQL Server GraphDB.

This stage is deliberately GraphDB-only for writes. It reads the validated
Stage 1-6 baseline and Stage 7 source-context role layer, then creates a new
versioned state-policy run under the SQL Server [graph] schema.

It does NOT:
- modify reference/stg/dds/work/consumption schemas
- modify the frozen Stage 1-6 baseline rows
- modify the Stage 7 applicability rows
- read or write patient records
- resolve rule overlaps

It DOES:
- define reviewed mutually-exclusive/current-state groups
- preserve placenta-previa source states as distinct state members
- define a small reviewed coexistence-policy seed set
- publish the same policy as SQL Server native graph nodes/edges
- default every unspecified condition pair to REVIEW_REQUIRED
- fail closed if required parent state or approved seed mappings are missing
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, Iterable, List, Sequence, Tuple

from graphdb_common import (
    add_connection_args,
    connect,
    executemany,
    new_run_id,
    rows_as_dicts,
    scalar,
)


STAGE = "CONDITION_STATE_POLICY_BUILD"
READY_STATUS = "CONDITION_STATE_POLICY_READY"
COMPLETE_STAGE = "CONDITION_STATE_POLICY_COMPLETE"
DEFAULT_UNSPECIFIED_PAIR_POLICY = "REVIEW_REQUIRED"


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument(
        "--applicability-run-id",
        required=True,
        help="Stage-7 applicability run UUID with status SOURCE_CONTEXT_ROLES_READY.",
    )
    p.add_argument(
        "--state-policy-run-id",
        default=None,
        help="Optional Stage-8 run UUID. A new UUID is generated when omitted.",
    )
    return p.parse_args()


def ensure_tables(cur) -> None:
    """Create only graph.ac_* Stage-8 objects."""

    cur.execute("""
    IF OBJECT_ID('graph.ac_state_policy_run','U') IS NULL
    CREATE TABLE graph.ac_state_policy_run(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        status VARCHAR(50) NOT NULL,
        current_stage VARCHAR(100) NULL,
        default_unspecified_pair_policy VARCHAR(60) NOT NULL,
        schema_version VARCHAR(40) NOT NULL,
        started_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        updated_at DATETIME2(3) NULL,
        group_count INT NULL,
        member_count INT NULL,
        coexistence_policy_count INT NULL,
        native_node_count INT NULL,
        native_edge_count INT NULL,
        validation_error_count INT NULL,
        error_message NVARCHAR(4000) NULL
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_condition_state_group','U') IS NULL
    CREATE TABLE graph.ac_condition_state_group(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        applicability_run_id UNIQUEIDENTIFIER NOT NULL,
        baseline_run_id UNIQUEIDENTIFIER NOT NULL,
        group_code VARCHAR(120) NOT NULL,
        group_name NVARCHAR(300) NOT NULL,
        group_type VARCHAR(80) NOT NULL,
        exclusivity_scope VARCHAR(80) NOT NULL,
        default_resolution VARCHAR(100) NOT NULL,
        execution_allowed BIT NOT NULL,
        review_status VARCHAR(60) NOT NULL,
        decision_basis VARCHAR(120) NOT NULL,
        note NVARCHAR(2000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_condition_state_group PRIMARY KEY(state_policy_run_id, group_code)
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_condition_state_member','U') IS NULL
    CREATE TABLE graph.ac_condition_state_member(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        group_code VARCHAR(120) NOT NULL,
        member_code VARCHAR(160) NOT NULL,
        member_name NVARCHAR(500) NOT NULL,
        member_type VARCHAR(60) NOT NULL,
        canonical_condition_code VARCHAR(120) NULL,
        condition_key VARCHAR(128) NULL,
        canonical_target_hint VARCHAR(120) NULL,
        context_state VARCHAR(80) NULL,
        member_rank INT NULL,
        review_status VARCHAR(60) NOT NULL,
        decision_basis VARCHAR(120) NOT NULL,
        note NVARCHAR(2000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_condition_state_member PRIMARY KEY(
            state_policy_run_id, group_code, member_code
        )
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_condition_coexistence_policy','U') IS NULL
    CREATE TABLE graph.ac_condition_coexistence_policy(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        policy_key VARCHAR(300) NOT NULL,
        left_entity_key VARCHAR(180) NOT NULL,
        left_entity_type VARCHAR(40) NOT NULL,
        left_entity_code VARCHAR(120) NOT NULL,
        left_entity_label NVARCHAR(300) NOT NULL,
        right_entity_key VARCHAR(180) NOT NULL,
        right_entity_type VARCHAR(40) NOT NULL,
        right_entity_code VARCHAR(120) NOT NULL,
        right_entity_label NVARCHAR(300) NOT NULL,
        relationship_type VARCHAR(80) NOT NULL,
        resolution VARCHAR(120) NOT NULL,
        symmetric_flag BIT NOT NULL,
        execution_allowed BIT NOT NULL,
        review_status VARCHAR(60) NOT NULL,
        decision_basis VARCHAR(120) NOT NULL,
        note NVARCHAR(2000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_condition_coexistence_policy PRIMARY KEY(
            state_policy_run_id, policy_key
        )
    )
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_state_policy_validation_issue','U') IS NULL
    CREATE TABLE graph.ac_state_policy_validation_issue(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        issue_id BIGINT IDENTITY(1,1) NOT NULL,
        severity VARCHAR(20) NOT NULL,
        issue_type VARCHAR(100) NOT NULL,
        object_key NVARCHAR(500) NULL,
        details NVARCHAR(3000) NULL,
        created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
        CONSTRAINT PK_ac_state_policy_validation_issue PRIMARY KEY(
            state_policy_run_id, issue_id
        )
    )
    """)

    # Native SQL Server graph representation for Stage-8 policy.
    cur.execute("""
    IF OBJECT_ID('graph.ac_state_group_node','U') IS NULL
    CREATE TABLE graph.ac_state_group_node(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        group_code VARCHAR(120) NOT NULL,
        group_name NVARCHAR(300) NOT NULL,
        group_type VARCHAR(80) NOT NULL,
        exclusivity_scope VARCHAR(80) NOT NULL,
        default_resolution VARCHAR(100) NOT NULL,
        execution_allowed BIT NOT NULL,
        review_status VARCHAR(60) NOT NULL
    ) AS NODE
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_state_member_node','U') IS NULL
    CREATE TABLE graph.ac_state_member_node(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        group_code VARCHAR(120) NOT NULL,
        member_code VARCHAR(160) NOT NULL,
        member_name NVARCHAR(500) NOT NULL,
        member_type VARCHAR(60) NOT NULL,
        canonical_condition_code VARCHAR(120) NULL,
        condition_key VARCHAR(128) NULL,
        canonical_target_hint VARCHAR(120) NULL,
        context_state VARCHAR(80) NULL,
        review_status VARCHAR(60) NOT NULL
    ) AS NODE
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_state_member_of_edge','U') IS NULL
    CREATE TABLE graph.ac_state_member_of_edge(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        group_code VARCHAR(120) NOT NULL,
        member_code VARCHAR(160) NOT NULL,
        relationship_type VARCHAR(60) NOT NULL,
        review_status VARCHAR(60) NOT NULL
    ) AS EDGE
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_coexistence_entity_node','U') IS NULL
    CREATE TABLE graph.ac_coexistence_entity_node(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        entity_key VARCHAR(180) NOT NULL,
        entity_type VARCHAR(40) NOT NULL,
        entity_code VARCHAR(120) NOT NULL,
        entity_label NVARCHAR(300) NOT NULL
    ) AS NODE
    """)

    cur.execute("""
    IF OBJECT_ID('graph.ac_coexistence_policy_edge','U') IS NULL
    CREATE TABLE graph.ac_coexistence_policy_edge(
        state_policy_run_id UNIQUEIDENTIFIER NOT NULL,
        policy_key VARCHAR(300) NOT NULL,
        relationship_type VARCHAR(80) NOT NULL,
        resolution VARCHAR(120) NOT NULL,
        symmetric_flag BIT NOT NULL,
        execution_allowed BIT NOT NULL,
        review_status VARCHAR(60) NOT NULL,
        decision_basis VARCHAR(120) NOT NULL
    ) AS EDGE
    """)

    # Helpful relational indexes. They remain inside the graph schema.
    cur.execute("""
    IF NOT EXISTS (
        SELECT 1 FROM sys.indexes
         WHERE object_id=OBJECT_ID('graph.ac_condition_state_member')
           AND name='IX_ac_condition_state_member_code'
    )
    CREATE INDEX IX_ac_condition_state_member_code
        ON graph.ac_condition_state_member(state_policy_run_id, member_code)
    """)

    cur.execute("""
    IF NOT EXISTS (
        SELECT 1 FROM sys.indexes
         WHERE object_id=OBJECT_ID('graph.ac_condition_coexistence_policy')
           AND name='IX_ac_condition_coexistence_entity'
    )
    CREATE INDEX IX_ac_condition_coexistence_entity
        ON graph.ac_condition_coexistence_policy(
            state_policy_run_id, left_entity_key, right_entity_key
        )
    """)


def canonical_pair(
    left_type: str,
    left_code: str,
    left_label: str,
    right_type: str,
    right_code: str,
    right_label: str,
) -> Tuple[str, str, str, str, str, str, str]:
    """Return a deterministic symmetric pair and policy key."""
    left_key = f"{left_type}:{left_code}"
    right_key = f"{right_type}:{right_code}"
    if right_key < left_key:
        left_type, right_type = right_type, left_type
        left_code, right_code = right_code, left_code
        left_label, right_label = right_label, left_label
        left_key, right_key = right_key, left_key
    return (
        f"{left_key}|{right_key}",
        left_key,
        left_type,
        left_code,
        left_label,
        right_key,
        right_type,
        right_code,
        right_label,
    )


def require_approved_canonical_codes(cur, baseline_run_id: str, codes: Sequence[str]) -> Dict[str, Dict[str, Any]]:
    placeholders = ",".join("?" for _ in codes)
    rows = rows_as_dicts(
        cur,
        f"""
        SELECT canonical_condition_code, canonical_condition_name,
               canonical_family, mapping_status, clinical_review_status
          FROM graph.ac_canonical_condition
         WHERE run_id=?
           AND canonical_condition_code IN ({placeholders})
        """,
        baseline_run_id,
        *codes,
    )
    found = {str(r["canonical_condition_code"]): r for r in rows}
    missing = [c for c in codes if c not in found]
    if missing:
        raise RuntimeError(f"Missing required canonical baseline codes: {missing}")
    bad = [
        c for c in codes
        if str(found[c].get("mapping_status") or "") != "APPROVED_BASELINE"
    ]
    if bad:
        raise RuntimeError(f"Required state members are not APPROVED_BASELINE: {bad}")
    return found


def add_validation_issue(cur, run_id: str, severity: str, issue_type: str, object_key: str, details: str) -> None:
    cur.execute(
        """
        INSERT INTO graph.ac_state_policy_validation_issue(
            state_policy_run_id,severity,issue_type,object_key,details
        ) VALUES (?,?,?,?,?)
        """,
        run_id,
        severity,
        issue_type,
        object_key,
        details[:3000],
    )


def main() -> None:
    args = parse_args()
    applicability_run_id = new_run_id(args.applicability_run_id)
    state_policy_run_id = new_run_id(args.state_policy_run_id)
    conn = connect(args)
    baseline_run_id = None

    try:
        cur = conn.cursor()
        ensure_tables(cur)

        app_rows = rows_as_dicts(
            cur,
            """
            SELECT applicability_run_id, baseline_run_id, status, current_stage,
                   source_context_count, duplicate_group_count, duplicate_row_count
              FROM graph.ac_applicability_run
             WHERE applicability_run_id=?
            """,
            applicability_run_id,
        )
        if not app_rows:
            raise RuntimeError(f"Stage-7 applicability run not found: {applicability_run_id}")
        app = app_rows[0]
        baseline_run_id = str(app["baseline_run_id"])
        if app["status"] != "SOURCE_CONTEXT_ROLES_READY":
            raise RuntimeError(
                "Stage-7 applicability run is not ready: "
                f"status={app['status']} stage={app['current_stage']}"
            )

        baseline = rows_as_dicts(
            cur,
            """
            SELECT run_id,status,current_stage,source_condition_count,
                   source_rule_count,source_activity_count,unresolved_rule_count
              FROM graph.ac_pipeline_run
             WHERE run_id=?
            """,
            baseline_run_id,
        )
        if not baseline:
            raise RuntimeError(f"Baseline run not found: {baseline_run_id}")
        b = baseline[0]
        if b["status"] != "CANONICAL_BASELINE_READY" or b["current_stage"] != "VALIDATION_COMPLETE":
            raise RuntimeError(
                "Baseline is no longer in the validated publishable state: "
                f"status={b['status']} stage={b['current_stage']}"
            )
        if int(b.get("unresolved_rule_count") or 0) != 0:
            raise RuntimeError("Baseline contains unresolved rule-condition links.")

        existing = rows_as_dicts(
            cur,
            """
            SELECT applicability_run_id,baseline_run_id
              FROM graph.ac_state_policy_run
             WHERE state_policy_run_id=?
            """,
            state_policy_run_id,
        )
        if existing:
            if str(existing[0]["applicability_run_id"]) != applicability_run_id:
                raise RuntimeError("Existing state_policy_run_id points to a different applicability run.")
            if str(existing[0]["baseline_run_id"]) != baseline_run_id:
                raise RuntimeError("Existing state_policy_run_id points to a different baseline run.")
            cur.execute(
                """
                UPDATE graph.ac_state_policy_run
                   SET status='RUNNING',current_stage=?,updated_at=SYSUTCDATETIME(),
                       error_message=NULL
                 WHERE state_policy_run_id=?
                """,
                STAGE,
                state_policy_run_id,
            )
        else:
            cur.execute(
                """
                INSERT INTO graph.ac_state_policy_run(
                    state_policy_run_id,applicability_run_id,baseline_run_id,
                    status,current_stage,default_unspecified_pair_policy,schema_version
                ) VALUES (?,?,?,'RUNNING',?,?,'STAGE8_V1')
                """,
                state_policy_run_id,
                applicability_run_id,
                baseline_run_id,
                STAGE,
                DEFAULT_UNSPECIFIED_PAIR_POLICY,
            )

        # Stage 8 is rerunnable for the same state_policy_run_id. Delete only
        # Stage-8-owned rows for that run. Edge rows are removed before nodes.
        for table in [
            "graph.ac_state_member_of_edge",
            "graph.ac_coexistence_policy_edge",
            "graph.ac_state_member_node",
            "graph.ac_state_group_node",
            "graph.ac_coexistence_entity_node",
            "graph.ac_condition_state_member",
            "graph.ac_condition_state_group",
            "graph.ac_condition_coexistence_policy",
            "graph.ac_state_policy_validation_issue",
        ]:
            cur.execute(f"DELETE FROM {table} WHERE state_policy_run_id=?", state_policy_run_id)

        approved_codes = [
            "DIABETES_GDM_A1",
            "DIABETES_GDM_A2",
            "HTN_CHRONIC_NO_MED",
            "HTN_CHRONIC_ON_MED",
            "OBESITY_CLASS_I",
            "OBESITY_CLASS_II",
            "OBESITY_CLASS_III",
        ]
        canonical = require_approved_canonical_codes(cur, baseline_run_id, approved_codes)

        placenta_rows = rows_as_dicts(
            cur,
            """
            SELECT condition_key,source_condition_name,source_role,
                   patient_match_mode,context_state,canonical_target_hint,
                   review_status,decision_method
              FROM graph.ac_source_context_role
             WHERE applicability_run_id=?
               AND canonical_target_hint='PLACENTA_PREVIA'
               AND source_role='CLINICAL_STATE'
               AND context_state IN ('SUSPECTED','PERSISTENT')
             ORDER BY context_state,condition_key
            """,
            applicability_run_id,
        )
        states = {str(r["context_state"]): r for r in placenta_rows}
        if set(states) != {"SUSPECTED", "PERSISTENT"} or len(placenta_rows) != 2:
            raise RuntimeError(
                "Stage-7 Placenta Previa states are incomplete or duplicated. "
                f"Expected exactly SUSPECTED and PERSISTENT; found={[(r.get('context_state'), r.get('condition_key')) for r in placenta_rows]}"
            )
        for state_name, row in states.items():
            if row["patient_match_mode"] != "STATE_SPECIFIC_PROFILE_REQUIRED":
                raise RuntimeError(
                    f"Placenta Previa {state_name} is not state-specific in Stage 7: "
                    f"{row['patient_match_mode']}"
                )

        group_rows = [
            (
                state_policy_run_id, applicability_run_id, baseline_run_id,
                "DIABETES_GDM_CONTROL_STATE", "Gestational diabetes control state",
                "MUTUALLY_EXCLUSIVE_CURRENT_STATE", "CURRENT_PREGNANCY_EPISODE",
                "REQUIRE_SINGLE_RESOLVED_STATE", 1, "APPROVED_BASELINE",
                "LEGACY_3CONDITION_VALIDATION",
                "GDM A1 and GDM A2 are alternative current control states. This group does not include pre-gestational diabetes."
            ),
            (
                state_policy_run_id, applicability_run_id, baseline_run_id,
                "CHRONIC_HTN_MEDICATION_STATE", "Chronic hypertension medication state",
                "MUTUALLY_EXCLUSIVE_CURRENT_STATE", "CURRENT_PREGNANCY_EPISODE",
                "REQUIRE_SINGLE_RESOLVED_STATE", 1, "APPROVED_BASELINE",
                "LEGACY_HYPERTENSION_VALIDATION",
                "Chronic hypertension on-medication and not-on-medication are alternative current states. Unknown medication evidence must remain unresolved."
            ),
            (
                state_policy_run_id, applicability_run_id, baseline_run_id,
                "OBESITY_CLASS_STATE", "Current obesity class",
                "MUTUALLY_EXCLUSIVE_CURRENT_STATE", "CURRENT_PREGNANCY_EPISODE",
                "REQUIRE_SINGLE_RESOLVED_STATE", 1, "APPROVED_BASELINE",
                "LEGACY_3CONDITION_VALIDATION",
                "Class I, II, and III are alternative current BMI classes. The broader OBESITY_BASELINE concept is intentionally not a class-state member."
            ),
            (
                state_policy_run_id, applicability_run_id, baseline_run_id,
                "PLACENTA_PREVIA_STATE", "Placenta previa source state",
                "STATE_VARIANTS_CURRENT_EPISODE", "CURRENT_EVIDENCE_STATE",
                "PRESERVE_STATE_AND_REQUIRE_PROFILE", 0,
                "DESIGN_REVIEWED_PENDING_CLINICAL", "STAGE7_DUPLICATE_CONTEXT_REVIEW",
                "Suspected and persistent placenta previa remain distinct source states. They are not executable patient states until a governed profile is approved."
            ),
        ]
        executemany(
            cur,
            """
            INSERT INTO graph.ac_condition_state_group(
                state_policy_run_id,applicability_run_id,baseline_run_id,
                group_code,group_name,group_type,exclusivity_scope,
                default_resolution,execution_allowed,review_status,
                decision_basis,note
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            group_rows,
        )

        member_rows: List[Tuple[Any, ...]] = []

        def add_canonical_member(group_code: str, code: str, rank: int, note: str) -> None:
            row = canonical[code]
            member_rows.append((
                state_policy_run_id,
                group_code,
                code,
                row["canonical_condition_name"],
                "CANONICAL_CONDITION",
                code,
                None,
                None,
                None,
                rank,
                "APPROVED_BASELINE",
                "APPROVED_CANONICAL_STATE_SEED",
                note,
            ))

        add_canonical_member("DIABETES_GDM_CONTROL_STATE", "DIABETES_GDM_A1", 1,
                             "Diet-controlled gestational diabetes state.")
        add_canonical_member("DIABETES_GDM_CONTROL_STATE", "DIABETES_GDM_A2", 2,
                             "Medication-controlled gestational diabetes state.")
        add_canonical_member("CHRONIC_HTN_MEDICATION_STATE", "HTN_CHRONIC_NO_MED", 1,
                             "Current chronic hypertension with governed evidence of no medication state.")
        add_canonical_member("CHRONIC_HTN_MEDICATION_STATE", "HTN_CHRONIC_ON_MED", 2,
                             "Current chronic hypertension with governed evidence of medication state.")
        add_canonical_member("OBESITY_CLASS_STATE", "OBESITY_CLASS_I", 1,
                             "Current BMI class I state.")
        add_canonical_member("OBESITY_CLASS_STATE", "OBESITY_CLASS_II", 2,
                             "Current BMI class II state.")
        add_canonical_member("OBESITY_CLASS_STATE", "OBESITY_CLASS_III", 3,
                             "Current BMI class III state.")

        for rank, state_name in enumerate(["SUSPECTED", "PERSISTENT"], start=1):
            row = states[state_name]
            member_rows.append((
                state_policy_run_id,
                "PLACENTA_PREVIA_STATE",
                f"PLACENTA_PREVIA_{state_name}",
                f"Placenta Previa - {state_name.title()}",
                "SOURCE_CONTEXT_STATE",
                None,
                str(row["condition_key"]),
                "PLACENTA_PREVIA",
                state_name,
                rank,
                "DESIGN_REVIEWED_PENDING_CLINICAL",
                "STAGE7_DUPLICATE_CONTEXT_REVIEW",
                "Stage-7 source state retained without promoting it to an executable patient condition."
            ))

        executemany(
            cur,
            """
            INSERT INTO graph.ac_condition_state_member(
                state_policy_run_id,group_code,member_code,member_name,
                member_type,canonical_condition_code,condition_key,
                canonical_target_hint,context_state,member_rank,
                review_status,decision_basis,note
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            member_rows,
        )

        # Explicit coexistence seed only. Absence of a row means REVIEW_REQUIRED.
        coexistence_seed = [
            (
                "FAMILY", "DIABETES", "Diabetes",
                "FAMILY", "HYPERTENSION", "Hypertensive disorders",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                1, "APPROVED_BASELINE", "LEGACY_3CONDITION_VALIDATION",
                "Both condition families remain active. Any overlapping care rules are resolved later at rule level."
            ),
            (
                "FAMILY", "DIABETES", "Diabetes",
                "FAMILY", "OBESITY", "Obesity",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                1, "APPROVED_BASELINE", "LEGACY_3CONDITION_VALIDATION",
                "Diabetes does not delete Obesity. Preserve non-duplicate Obesity rules and resolve overlaps later."
            ),
            (
                "FAMILY", "HYPERTENSION", "Hypertensive disorders",
                "FAMILY", "OBESITY", "Obesity",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                1, "APPROVED_BASELINE", "LEGACY_3CONDITION_VALIDATION",
                "Hypertension and Obesity may coexist. Rule-level precedence is a separate policy concern."
            ),
            (
                "FAMILY", "HYPERTENSION", "Hypertensive disorders",
                "CONCEPT", "FGR", "Fetal Growth Restriction",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                0, "DESIGN_REVIEWED_PENDING_CLINICAL", "STAGE7_CONTEXT_DESIGN",
                "Design permits coexistence, but execution remains blocked until FGR patient matching is clinically approved."
            ),
            (
                "FAMILY", "HYPERTENSION", "Hypertensive disorders",
                "CONCEPT", "OLIGOHYDRAMNIOS", "Oligohydramnios",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                0, "DESIGN_REVIEWED_PENDING_CLINICAL", "STAGE7_CONTEXT_DESIGN",
                "Design permits coexistence, but execution remains blocked until oligohydramnios patient matching is clinically approved."
            ),
            (
                "FAMILY", "DIABETES", "Diabetes",
                "CONCEPT", "FGR", "Fetal Growth Restriction",
                "COEXISTENCE_ALLOWED", "KEEP_BOTH_CONDITIONS_RESOLVE_RULES_LATER",
                0, "DESIGN_REVIEWED_PENDING_CLINICAL", "STAGE7_CONTEXT_DESIGN",
                "Design permits coexistence, but execution remains blocked until FGR patient matching is clinically approved."
            ),
        ]

        coexistence_rows = []
        seen_policy_keys = set()
        for (
            lt, lc, ll, rt, rc, rl,
            relationship, resolution, execution_allowed,
            review_status, decision_basis, note,
        ) in coexistence_seed:
            (
                policy_key, left_key, lt2, lc2, ll2,
                right_key, rt2, rc2, rl2,
            ) = canonical_pair(lt, lc, ll, rt, rc, rl)
            if policy_key in seen_policy_keys:
                raise RuntimeError(f"Duplicate coexistence policy seed: {policy_key}")
            seen_policy_keys.add(policy_key)
            coexistence_rows.append((
                state_policy_run_id,
                policy_key,
                left_key,
                lt2,
                lc2,
                ll2,
                right_key,
                rt2,
                rc2,
                rl2,
                relationship,
                resolution,
                1,
                execution_allowed,
                review_status,
                decision_basis,
                note,
            ))

        executemany(
            cur,
            """
            INSERT INTO graph.ac_condition_coexistence_policy(
                state_policy_run_id,policy_key,
                left_entity_key,left_entity_type,left_entity_code,left_entity_label,
                right_entity_key,right_entity_type,right_entity_code,right_entity_label,
                relationship_type,resolution,symmetric_flag,execution_allowed,
                review_status,decision_basis,note
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            coexistence_rows,
        )

        # ------------------------------------------------------------------
        # Native SQL Server graph projection of the state/coexistence policy.
        # ------------------------------------------------------------------
        cur.execute(
            """
            INSERT INTO graph.ac_state_group_node(
                state_policy_run_id,group_code,group_name,group_type,
                exclusivity_scope,default_resolution,execution_allowed,review_status
            )
            SELECT state_policy_run_id,group_code,group_name,group_type,
                   exclusivity_scope,default_resolution,execution_allowed,review_status
              FROM graph.ac_condition_state_group
             WHERE state_policy_run_id=?
            """,
            state_policy_run_id,
        )

        cur.execute(
            """
            INSERT INTO graph.ac_state_member_node(
                state_policy_run_id,group_code,member_code,member_name,member_type,
                canonical_condition_code,condition_key,canonical_target_hint,
                context_state,review_status
            )
            SELECT state_policy_run_id,group_code,member_code,member_name,member_type,
                   canonical_condition_code,condition_key,canonical_target_hint,
                   context_state,review_status
              FROM graph.ac_condition_state_member
             WHERE state_policy_run_id=?
            """,
            state_policy_run_id,
        )

        cur.execute(
            """
            INSERT INTO graph.ac_state_member_of_edge(
                $from_id,$to_id,state_policy_run_id,group_code,member_code,
                relationship_type,review_status
            )
            SELECT m.$node_id,g.$node_id,?,m.group_code,m.member_code,
                   'MEMBER_OF_STATE_GROUP',m.review_status
              FROM graph.ac_state_member_node m
              JOIN graph.ac_state_group_node g
                ON g.state_policy_run_id=m.state_policy_run_id
               AND g.group_code=m.group_code
             WHERE m.state_policy_run_id=?
               AND g.state_policy_run_id=?
            """,
            state_policy_run_id,
            state_policy_run_id,
            state_policy_run_id,
        )

        cur.execute(
            """
            INSERT INTO graph.ac_coexistence_entity_node(
                state_policy_run_id,entity_key,entity_type,entity_code,entity_label
            )
            SELECT ?,x.entity_key,x.entity_type,x.entity_code,MAX(x.entity_label)
              FROM (
                    SELECT left_entity_key AS entity_key,
                           left_entity_type AS entity_type,
                           left_entity_code AS entity_code,
                           left_entity_label AS entity_label
                      FROM graph.ac_condition_coexistence_policy
                     WHERE state_policy_run_id=?
                    UNION ALL
                    SELECT right_entity_key,
                           right_entity_type,
                           right_entity_code,
                           right_entity_label
                      FROM graph.ac_condition_coexistence_policy
                     WHERE state_policy_run_id=?
                   ) x
             GROUP BY x.entity_key,x.entity_type,x.entity_code
            """,
            state_policy_run_id,
            state_policy_run_id,
            state_policy_run_id,
        )

        cur.execute(
            """
            INSERT INTO graph.ac_coexistence_policy_edge(
                $from_id,$to_id,state_policy_run_id,policy_key,
                relationship_type,resolution,symmetric_flag,execution_allowed,
                review_status,decision_basis
            )
            SELECT l.$node_id,r.$node_id,p.state_policy_run_id,p.policy_key,
                   p.relationship_type,p.resolution,p.symmetric_flag,
                   p.execution_allowed,p.review_status,p.decision_basis
              FROM graph.ac_condition_coexistence_policy p
              JOIN graph.ac_coexistence_entity_node l
                ON l.state_policy_run_id=p.state_policy_run_id
               AND l.entity_key=p.left_entity_key
              JOIN graph.ac_coexistence_entity_node r
                ON r.state_policy_run_id=p.state_policy_run_id
               AND r.entity_key=p.right_entity_key
             WHERE p.state_policy_run_id=?
            """,
            state_policy_run_id,
        )

        # -----------------------------
        # Fail-closed integrity checks.
        # -----------------------------
        group_count = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_condition_state_group WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        member_count = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_condition_state_member WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        coexistence_count = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_condition_coexistence_policy WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)

        if group_count != 4:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "STATE_GROUP_COUNT_MISMATCH", "GROUPS",
                                 f"Expected 4 state groups; found {group_count}.")
        if member_count != 9:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "STATE_MEMBER_COUNT_MISMATCH", "MEMBERS",
                                 f"Expected 9 state members; found {member_count}.")
        if coexistence_count != 6:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "COEXISTENCE_POLICY_COUNT_MISMATCH", "COEXISTENCE",
                                 f"Expected 6 coexistence policies; found {coexistence_count}.")

        # Approved mutually-exclusive groups must contain only approved baseline
        # canonical members and must have at least two alternatives.
        bad_approved_members = int(scalar(
            cur,
            """
            SELECT COUNT(*)
              FROM graph.ac_condition_state_member m
              JOIN graph.ac_condition_state_group g
                ON g.state_policy_run_id=m.state_policy_run_id
               AND g.group_code=m.group_code
             WHERE m.state_policy_run_id=?
               AND g.execution_allowed=1
               AND (
                    m.member_type <> 'CANONICAL_CONDITION'
                    OR m.review_status <> 'APPROVED_BASELINE'
                    OR m.canonical_condition_code IS NULL
               )
            """,
            state_policy_run_id,
        ) or 0)
        if bad_approved_members:
            add_validation_issue(
                cur, state_policy_run_id, "ERROR", "EXECUTABLE_STATE_MEMBER_NOT_APPROVED",
                "APPROVED_STATE_GROUPS",
                f"Found {bad_approved_members} executable state members that are not approved canonical conditions."
            )

        undersized_groups = rows_as_dicts(
            cur,
            """
            SELECT g.group_code,COUNT(m.member_code) AS member_count
              FROM graph.ac_condition_state_group g
              LEFT JOIN graph.ac_condition_state_member m
                ON m.state_policy_run_id=g.state_policy_run_id
               AND m.group_code=g.group_code
             WHERE g.state_policy_run_id=?
             GROUP BY g.group_code
            HAVING COUNT(m.member_code) < 2
            """,
            state_policy_run_id,
        )
        for row in undersized_groups:
            add_validation_issue(
                cur, state_policy_run_id, "ERROR", "STATE_GROUP_TOO_SMALL",
                row["group_code"],
                f"State group has fewer than two members: {row['member_count']}."
            )

        # Native graph counts must mirror relational policy rows.
        group_nodes = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_state_group_node WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        member_nodes = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_state_member_node WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        membership_edges = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_state_member_of_edge WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        coexistence_nodes = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_coexistence_entity_node WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)
        coexistence_edges = int(scalar(
            cur,
            "SELECT COUNT(*) FROM graph.ac_coexistence_policy_edge WHERE state_policy_run_id=?",
            state_policy_run_id,
        ) or 0)

        if group_nodes != group_count:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "STATE_GROUP_NODE_MISMATCH", "NATIVE_GRAPH",
                                 f"Relational groups={group_count}, native group nodes={group_nodes}.")
        if member_nodes != member_count:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "STATE_MEMBER_NODE_MISMATCH", "NATIVE_GRAPH",
                                 f"Relational members={member_count}, native member nodes={member_nodes}.")
        if membership_edges != member_count:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "STATE_MEMBERSHIP_EDGE_MISMATCH", "NATIVE_GRAPH",
                                 f"Expected {member_count} membership edges; found {membership_edges}.")
        if coexistence_edges != coexistence_count:
            add_validation_issue(cur, state_policy_run_id, "ERROR", "COEXISTENCE_EDGE_MISMATCH", "NATIVE_GRAPH",
                                 f"Relational coexistence policies={coexistence_count}, native edges={coexistence_edges}.")

        # There should be exactly 3 executable family coexistence policies.
        executable_coexistence = int(scalar(
            cur,
            """
            SELECT COUNT(*)
              FROM graph.ac_condition_coexistence_policy
             WHERE state_policy_run_id=?
               AND execution_allowed=1
               AND review_status='APPROVED_BASELINE'
            """,
            state_policy_run_id,
        ) or 0)
        if executable_coexistence != 3:
            add_validation_issue(
                cur, state_policy_run_id, "ERROR", "EXECUTABLE_COEXISTENCE_COUNT_MISMATCH",
                "APPROVED_COEXISTENCE",
                f"Expected exactly 3 approved executable coexistence policies; found {executable_coexistence}."
            )

        # Explicitly record that pending clinical policy is non-executable.
        pending_but_executable = int(scalar(
            cur,
            """
            SELECT COUNT(*)
              FROM graph.ac_condition_coexistence_policy
             WHERE state_policy_run_id=?
               AND review_status <> 'APPROVED_BASELINE'
               AND execution_allowed=1
            """,
            state_policy_run_id,
        ) or 0)
        if pending_but_executable:
            add_validation_issue(
                cur, state_policy_run_id, "ERROR", "PENDING_POLICY_MARKED_EXECUTABLE",
                "COEXISTENCE",
                f"Found {pending_but_executable} pending coexistence policies marked executable."
            )

        validation_errors = int(scalar(
            cur,
            """
            SELECT COUNT(*)
              FROM graph.ac_state_policy_validation_issue
             WHERE state_policy_run_id=? AND severity='ERROR'
            """,
            state_policy_run_id,
        ) or 0)

        native_node_count = group_nodes + member_nodes + coexistence_nodes
        native_edge_count = membership_edges + coexistence_edges

        if validation_errors:
            cur.execute(
                """
                UPDATE graph.ac_state_policy_run
                   SET status='FAILED_VALIDATION',current_stage='CONDITION_STATE_POLICY_VALIDATION',
                       updated_at=SYSUTCDATETIME(),group_count=?,member_count=?,
                       coexistence_policy_count=?,native_node_count=?,native_edge_count=?,
                       validation_error_count=?,error_message='Stage 8 fail-closed validation errors exist.'
                 WHERE state_policy_run_id=?
                """,
                group_count,
                member_count,
                coexistence_count,
                native_node_count,
                native_edge_count,
                validation_errors,
                state_policy_run_id,
            )
            conn.commit()
            raise RuntimeError(
                f"Stage 8 fail-closed validation failed with {validation_errors} error(s)."
            )

        cur.execute(
            """
            UPDATE graph.ac_state_policy_run
               SET status=?,current_stage=?,updated_at=SYSUTCDATETIME(),
                   group_count=?,member_count=?,coexistence_policy_count=?,
                   native_node_count=?,native_edge_count=?,validation_error_count=0,
                   error_message=NULL
             WHERE state_policy_run_id=?
            """,
            READY_STATUS,
            COMPLETE_STAGE,
            group_count,
            member_count,
            coexistence_count,
            native_node_count,
            native_edge_count,
            state_policy_run_id,
        )

        conn.commit()

        print("PASS: Stage 8 condition-state policy built in SQL Server GraphDB.")
        print(f"Baseline run ID:      {baseline_run_id}")
        print(f"Applicability run ID: {applicability_run_id}")
        print(f"State-policy run ID:  {state_policy_run_id}")
        print(f"State groups:         {group_count}")
        print(f"State members:        {member_count}")
        print(f"Coexistence policies: {coexistence_count}")
        print(f"Native graph nodes:   {native_node_count}")
        print(f"Native graph edges:   {native_edge_count}")
        print(f"Default unspecified pair policy: {DEFAULT_UNSPECIFIED_PAIR_POLICY}")
        print("Writes were limited to graph.ac_* Stage-8 objects.")
        print("Baseline and Stage-7 rows were not modified.")

    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        try:
            cur = conn.cursor()
            ensure_tables(cur)
            if scalar(
                cur,
                "SELECT COUNT(*) FROM graph.ac_state_policy_run WHERE state_policy_run_id=?",
                state_policy_run_id,
            ):
                cur.execute(
                    """
                    UPDATE graph.ac_state_policy_run
                       SET status='FAILED',current_stage=?,updated_at=SYSUTCDATETIME(),
                           error_message=?
                     WHERE state_policy_run_id=?
                    """,
                    STAGE,
                    str(exc)[:3900],
                    state_policy_run_id,
                )
                conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
