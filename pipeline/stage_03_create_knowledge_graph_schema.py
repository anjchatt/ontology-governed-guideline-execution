#!/usr/bin/env python3
"""Create the all-condition GraphDB relational and native graph objects.

This script only creates objects under schema [graph]. It does not alter
reference, stg, dds, work, or consumption objects.
"""
from __future__ import annotations

import argparse

from graphdb_common import add_connection_args, connect, ensure_schema


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--expected-database", required=True,
                   help="Exact database name of the isolated research database")
    p.add_argument("--confirm-rebuild", action="store_true",
                   help="Required with --rebuild because that option drops graph tables")
    p.add_argument("--rebuild", action="store_true", help="Drop only graph.ac_* objects before recreating them.")
    return p.parse_args()


def main():
    args = parse_args()
    if args.rebuild and not args.confirm_rebuild:
        raise SystemExit("Refusing to drop graph tables without --confirm-rebuild.")
    conn = connect(args)
    try:
        cur = conn.cursor()
        cur.execute("SELECT DB_NAME()")
        actual_database = str(cur.fetchone()[0])
        if actual_database.casefold() != args.expected_database.casefold():
            raise RuntimeError(f"Connected to {actual_database!r}; expected {args.expected_database!r}. No schema changes made.")
        ensure_schema(cur)

        edge_tables = [
            "ac_condition_has_rule_edge",
            "ac_rule_has_activity_edge",
            "ac_rule_from_section_edge",
            "ac_source_maps_to_canonical_edge",
        ]
        node_tables = [
            "ac_condition_node",
            "ac_rule_node",
            "ac_activity_node",
            "ac_section_node",
            "ac_canonical_condition_node",
        ]
        relational_tables = [
            "ac_validation_issue",
            "ac_rule_overlap",
            "ac_rule_normalized",
            "ac_family_priority",
            "ac_condition_family_member",
            "ac_condition_family",
            "ac_condition_canonical_map",
            "ac_canonical_condition",
            "ac_condition_semantics",
            "ac_rule_condition_reconciliation",
            "ac_source_rule",
            "ac_source_activity",
            "ac_source_condition",
            "ac_pipeline_run",
        ]

        if args.rebuild:
            for table in edge_tables + node_tables + relational_tables:
                cur.execute(f"IF OBJECT_ID('graph.{table}', 'U') IS NOT NULL DROP TABLE graph.[{table}]")

        ddl = [
            """
            IF OBJECT_ID('graph.ac_pipeline_run','U') IS NULL
            CREATE TABLE graph.ac_pipeline_run(
                run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
                status VARCHAR(30) NOT NULL,
                current_stage VARCHAR(80) NULL,
                started_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                updated_at DATETIME2(3) NULL,
                source_condition_count INT NULL,
                source_rule_count INT NULL,
                source_activity_count INT NULL,
                unresolved_rule_count INT NULL,
                overlap_count INT NULL,
                error_message NVARCHAR(4000) NULL
            )
            """,
            """
            IF OBJECT_ID('graph.ac_source_condition','U') IS NULL
            CREATE TABLE graph.ac_source_condition(
                run_id UNIQUEIDENTIFIER NOT NULL,
                condition_row_id BIGINT NULL,
                condition_key VARCHAR(128) NOT NULL,
                condition_name NVARCHAR(1000) NOT NULL,
                normalized_condition_name NVARCHAR(1000) NOT NULL,
                condition_category NVARCHAR(200) NULL,
                definition_or_trigger NVARCHAR(MAX) NULL,
                diagnosis_codes_json NVARCHAR(MAX) NULL,
                section_id VARCHAR(60) NULL,
                policy_code VARCHAR(100) NULL,
                source_page INT NULL,
                source_quote NVARCHAR(MAX) NULL,
                guideline_version VARCHAR(100) NULL,
                source_blob_path NVARCHAR(1000) NULL,
                content_hash VARCHAR(128) NULL,
                source_effective_from DATETIME2(7) NULL,
                source_run_id UNIQUEIDENTIFIER NULL,
                loaded_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_source_condition PRIMARY KEY(run_id, condition_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_source_activity','U') IS NULL
            CREATE TABLE graph.ac_source_activity(
                run_id UNIQUEIDENTIFIER NOT NULL,
                activity_row_id BIGINT NULL,
                activity_key VARCHAR(128) NOT NULL,
                test_name NVARCHAR(1000) NULL,
                canonical_test_name NVARCHAR(1000) NULL,
                test_name_recognised BIT NULL,
                cpt_codes_json NVARCHAR(MAX) NULL,
                normalized_cpt_codes_json NVARCHAR(MAX) NULL,
                content_hash VARCHAR(128) NULL,
                source_effective_from DATETIME2(7) NULL,
                source_run_id UNIQUEIDENTIFIER NULL,
                loaded_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_source_activity PRIMARY KEY(run_id, activity_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_source_rule','U') IS NULL
            CREATE TABLE graph.ac_source_rule(
                run_id UNIQUEIDENTIFIER NOT NULL,
                rule_row_id BIGINT NULL,
                rule_key VARCHAR(128) NOT NULL,
                original_condition_key VARCHAR(128) NULL,
                activity_key VARCHAR(128) NULL,
                condition_name NVARCHAR(1000) NOT NULL,
                normalized_condition_name NVARCHAR(1000) NOT NULL,
                test_name NVARCHAR(1000) NULL,
                cpt_codes_json NVARCHAR(MAX) NULL,
                normalized_cpt_codes_json NVARCHAR(MAX) NULL,
                start_week DECIMAL(8,2) NULL,
                end_week DECIMAL(8,2) NULL,
                timing_text NVARCHAR(MAX) NULL,
                frequency NVARCHAR(1000) NULL,
                qualifier NVARCHAR(MAX) NULL,
                section_id VARCHAR(60) NULL,
                policy_code VARCHAR(100) NULL,
                source_page INT NULL,
                source_quote NVARCHAR(MAX) NULL,
                guideline_version VARCHAR(100) NULL,
                source_blob_path NVARCHAR(1000) NULL,
                content_hash VARCHAR(128) NULL,
                source_effective_from DATETIME2(7) NULL,
                source_run_id UNIQUEIDENTIFIER NULL,
                loaded_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_source_rule PRIMARY KEY(run_id, rule_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_rule_condition_reconciliation','U') IS NULL
            CREATE TABLE graph.ac_rule_condition_reconciliation(
                run_id UNIQUEIDENTIFIER NOT NULL,
                rule_key VARCHAR(128) NOT NULL,
                original_condition_key VARCHAR(128) NULL,
                resolved_condition_key VARCHAR(128) NULL,
                resolution_method VARCHAR(60) NOT NULL,
                candidate_count INT NOT NULL,
                resolution_status VARCHAR(30) NOT NULL,
                original_condition_name NVARCHAR(1000) NULL,
                section_id VARCHAR(60) NULL,
                created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_rule_condition_reconciliation PRIMARY KEY(run_id, rule_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_condition_semantics','U') IS NULL
            CREATE TABLE graph.ac_condition_semantics(
                run_id UNIQUEIDENTIFIER NOT NULL,
                condition_key VARCHAR(128) NOT NULL,
                semantic_type VARCHAR(60) NOT NULL,
                semantic_method VARCHAR(60) NOT NULL,
                review_required BIT NOT NULL,
                note NVARCHAR(1000) NULL,
                CONSTRAINT PK_ac_condition_semantics PRIMARY KEY(run_id, condition_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_canonical_condition','U') IS NULL
            CREATE TABLE graph.ac_canonical_condition(
                run_id UNIQUEIDENTIFIER NOT NULL,
                canonical_condition_code VARCHAR(100) NOT NULL,
                canonical_condition_name NVARCHAR(1000) NOT NULL,
                canonical_family VARCHAR(100) NULL,
                subtype NVARCHAR(300) NULL,
                mapping_status VARCHAR(30) NOT NULL,
                clinical_review_status VARCHAR(30) NOT NULL,
                source_of_decision VARCHAR(100) NULL,
                note NVARCHAR(1000) NULL,
                CONSTRAINT PK_ac_canonical_condition PRIMARY KEY(run_id, canonical_condition_code)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_condition_canonical_map','U') IS NULL
            CREATE TABLE graph.ac_condition_canonical_map(
                run_id UNIQUEIDENTIFIER NOT NULL,
                condition_key VARCHAR(128) NOT NULL,
                canonical_condition_code VARCHAR(100) NOT NULL,
                relationship_type VARCHAR(40) NOT NULL,
                mapping_status VARCHAR(30) NOT NULL,
                mapping_method VARCHAR(80) NOT NULL,
                review_required BIT NOT NULL,
                note NVARCHAR(1000) NULL,
                CONSTRAINT PK_ac_condition_canonical_map PRIMARY KEY(run_id, condition_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_condition_family','U') IS NULL
            CREATE TABLE graph.ac_condition_family(
                run_id UNIQUEIDENTIFIER NOT NULL,
                family_code VARCHAR(60) NOT NULL,
                family_name NVARCHAR(300) NOT NULL,
                family_type VARCHAR(40) NOT NULL,
                CONSTRAINT PK_ac_condition_family PRIMARY KEY(run_id, family_code)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_condition_family_member','U') IS NULL
            CREATE TABLE graph.ac_condition_family_member(
                run_id UNIQUEIDENTIFIER NOT NULL,
                condition_key VARCHAR(128) NOT NULL,
                family_code VARCHAR(60) NOT NULL,
                membership_status VARCHAR(30) NOT NULL,
                mapping_method VARCHAR(80) NOT NULL,
                review_required BIT NOT NULL,
                note NVARCHAR(1000) NULL,
                CONSTRAINT PK_ac_condition_family_member PRIMARY KEY(run_id, condition_key, family_code)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_family_priority','U') IS NULL
            CREATE TABLE graph.ac_family_priority(
                run_id UNIQUEIDENTIFIER NOT NULL,
                family_code VARCHAR(60) NOT NULL,
                priority_rank INT NOT NULL,
                applies_to VARCHAR(60) NOT NULL,
                status VARCHAR(30) NOT NULL,
                note NVARCHAR(1000) NULL,
                CONSTRAINT PK_ac_family_priority PRIMARY KEY(run_id, family_code)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_rule_normalized','U') IS NULL
            CREATE TABLE graph.ac_rule_normalized(
                run_id UNIQUEIDENTIFIER NOT NULL,
                rule_key VARCHAR(128) NOT NULL,
                resolved_condition_key VARCHAR(128) NOT NULL,
                normalized_activity_name NVARCHAR(1000) NOT NULL,
                normalized_cpt_codes_json NVARCHAR(MAX) NOT NULL,
                normalized_timing_text NVARCHAR(MAX) NULL,
                normalized_frequency NVARCHAR(1000) NULL,
                normalized_qualifier NVARCHAR(MAX) NULL,
                rule_signature VARCHAR(64) NOT NULL,
                activity_cpt_signature VARCHAR(64) NOT NULL,
                CONSTRAINT PK_ac_rule_normalized PRIMARY KEY(run_id, rule_key)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_rule_overlap','U') IS NULL
            CREATE TABLE graph.ac_rule_overlap(
                run_id UNIQUEIDENTIFIER NOT NULL,
                overlap_id BIGINT IDENTITY(1,1) NOT NULL,
                rule_key_1 VARCHAR(128) NOT NULL,
                rule_key_2 VARCHAR(128) NOT NULL,
                condition_key_1 VARCHAR(128) NOT NULL,
                condition_key_2 VARCHAR(128) NOT NULL,
                normalized_activity_name NVARCHAR(1000) NOT NULL,
                overlap_type VARCHAR(60) NOT NULL,
                suggested_resolution VARCHAR(80) NOT NULL,
                review_required BIT NOT NULL,
                details NVARCHAR(2000) NULL,
                created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_rule_overlap PRIMARY KEY(run_id, overlap_id)
            )
            """,
            """
            IF OBJECT_ID('graph.ac_validation_issue','U') IS NULL
            CREATE TABLE graph.ac_validation_issue(
                run_id UNIQUEIDENTIFIER NOT NULL,
                issue_id BIGINT IDENTITY(1,1) NOT NULL,
                severity VARCHAR(20) NOT NULL,
                issue_type VARCHAR(80) NOT NULL,
                object_type VARCHAR(40) NULL,
                object_key NVARCHAR(300) NULL,
                details NVARCHAR(3000) NULL,
                created_at DATETIME2(3) NOT NULL DEFAULT SYSUTCDATETIME(),
                CONSTRAINT PK_ac_validation_issue PRIMARY KEY(run_id, issue_id)
            )
            """,
        ]
        for stmt in ddl:
            cur.execute(stmt)

        # Native SQL Server graph tables. Names are intentionally ac_* so the
        # existing hypertension POC graph remains untouched.
        graph_ddl = [
            """
            IF OBJECT_ID('graph.ac_condition_node','U') IS NULL
            CREATE TABLE graph.ac_condition_node(
                run_id UNIQUEIDENTIFIER NOT NULL,
                condition_key VARCHAR(128) NOT NULL,
                condition_name NVARCHAR(1000) NOT NULL,
                condition_category NVARCHAR(200) NULL,
                section_id VARCHAR(60) NULL,
                semantic_type VARCHAR(60) NULL
            ) AS NODE
            """,
            """
            IF OBJECT_ID('graph.ac_canonical_condition_node','U') IS NULL
            CREATE TABLE graph.ac_canonical_condition_node(
                run_id UNIQUEIDENTIFIER NOT NULL,
                canonical_condition_code VARCHAR(100) NOT NULL,
                canonical_condition_name NVARCHAR(1000) NOT NULL,
                canonical_family VARCHAR(100) NULL,
                mapping_status VARCHAR(30) NOT NULL
            ) AS NODE
            """,
            """
            IF OBJECT_ID('graph.ac_rule_node','U') IS NULL
            CREATE TABLE graph.ac_rule_node(
                run_id UNIQUEIDENTIFIER NOT NULL,
                rule_key VARCHAR(128) NOT NULL,
                condition_key VARCHAR(128) NOT NULL,
                activity_key VARCHAR(128) NULL,
                test_name NVARCHAR(1000) NULL,
                normalized_activity_name NVARCHAR(1000) NULL,
                start_week DECIMAL(8,2) NULL,
                end_week DECIMAL(8,2) NULL,
                timing_text NVARCHAR(MAX) NULL,
                frequency NVARCHAR(1000) NULL,
                qualifier NVARCHAR(MAX) NULL,
                source_page INT NULL,
                section_id VARCHAR(60) NULL,
                policy_code VARCHAR(100) NULL
            ) AS NODE
            """,
            """
            IF OBJECT_ID('graph.ac_activity_node','U') IS NULL
            CREATE TABLE graph.ac_activity_node(
                run_id UNIQUEIDENTIFIER NOT NULL,
                activity_key VARCHAR(128) NOT NULL,
                test_name NVARCHAR(1000) NULL,
                canonical_test_name NVARCHAR(1000) NULL,
                cpt_codes_json NVARCHAR(MAX) NULL
            ) AS NODE
            """,
            """
            IF OBJECT_ID('graph.ac_section_node','U') IS NULL
            CREATE TABLE graph.ac_section_node(
                run_id UNIQUEIDENTIFIER NOT NULL,
                section_node_key VARCHAR(300) NOT NULL,
                section_id VARCHAR(60) NULL,
                policy_code VARCHAR(100) NULL,
                source_page INT NULL,
                guideline_version VARCHAR(100) NULL
            ) AS NODE
            """,
            """IF OBJECT_ID('graph.ac_condition_has_rule_edge','U') IS NULL CREATE TABLE graph.ac_condition_has_rule_edge(run_id UNIQUEIDENTIFIER NOT NULL, basis VARCHAR(80) NULL) AS EDGE""",
            """IF OBJECT_ID('graph.ac_rule_has_activity_edge','U') IS NULL CREATE TABLE graph.ac_rule_has_activity_edge(run_id UNIQUEIDENTIFIER NOT NULL, basis VARCHAR(80) NULL) AS EDGE""",
            """IF OBJECT_ID('graph.ac_rule_from_section_edge','U') IS NULL CREATE TABLE graph.ac_rule_from_section_edge(run_id UNIQUEIDENTIFIER NOT NULL, basis VARCHAR(80) NULL) AS EDGE""",
            """IF OBJECT_ID('graph.ac_source_maps_to_canonical_edge','U') IS NULL CREATE TABLE graph.ac_source_maps_to_canonical_edge(run_id UNIQUEIDENTIFIER NOT NULL, relationship_type VARCHAR(40) NULL, mapping_status VARCHAR(30) NULL) AS EDGE""",
        ]
        for stmt in graph_ddl:
            cur.execute(stmt)

        # Helpful non-graph indexes.
        # Keep index keys narrow. The source condition/activity text can be long,
        # so we intentionally do not index those NVARCHAR(1000) columns.
        index_ddl = [
            "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE object_id=OBJECT_ID('graph.ac_rule_condition_reconciliation') AND name='IX_ac_rule_recon_status') CREATE INDEX IX_ac_rule_recon_status ON graph.ac_rule_condition_reconciliation(run_id, resolution_status)",
            "IF NOT EXISTS (SELECT 1 FROM sys.indexes WHERE object_id=OBJECT_ID('graph.ac_condition_canonical_map') AND name='IX_ac_condition_map_status') CREATE INDEX IX_ac_condition_map_status ON graph.ac_condition_canonical_map(run_id, mapping_status)",
        ]
        for stmt in index_ddl:
            cur.execute(stmt)

        conn.commit()
        print("PASS: graph.ac_* schema objects are ready.")
        if args.rebuild:
            print("Rebuild affected only graph.ac_* objects. Existing hypertension POC objects were not touched.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
