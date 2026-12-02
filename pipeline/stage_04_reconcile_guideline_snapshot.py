#!/usr/bin/env python3
"""Snapshot current eviCore reference data into graph schema and reconcile rule keys.

Reconciliation is fail-closed:
1. Exact current condition_key match.
2. If the key is stale, normalized condition name + same section_id must resolve
   to exactly one current condition.
3. Ambiguous or unresolved rules stop the pipeline.
"""
from __future__ import annotations

import argparse

from graphdb_common import (
    add_connection_args,
    connect,
    executemany,
    fail_run,
    finish_stage,
    new_run_id,
    normalize_codes,
    normalize_text,
    print_count,
    rows_as_dicts,
    scalar,
    start_run,
)


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--run-id", required=True)
    return p.parse_args()


def main():
    args = parse_args()
    run_id = new_run_id(args.run_id)
    stage = "SNAPSHOT_RECONCILE"
    conn = connect(args)
    try:
        cur = conn.cursor()
        start_run(cur, run_id, stage)

        # Remove only this run if rerun.
        for table in [
            "ac_validation_issue", "ac_rule_overlap", "ac_rule_normalized",
            "ac_family_priority", "ac_condition_family_member", "ac_condition_family",
            "ac_condition_canonical_map", "ac_canonical_condition", "ac_condition_semantics",
            "ac_rule_condition_reconciliation", "ac_source_rule", "ac_source_activity", "ac_source_condition",
        ]:
            cur.execute(f"DELETE FROM graph.{table} WHERE run_id=?", run_id)

        conditions = rows_as_dicts(cur, """
            SELECT condition_row_id, condition_key, condition_name, condition_category,
                   definition_or_trigger, diagnosis_codes_json, section_id, policy_code,
                   source_page, source_quote, guideline_version, source_blob_path,
                   content_hash, effective_from, run_id AS source_run_id
              FROM reference.evicore_condition
             WHERE is_current=1
        """)
        activities = rows_as_dicts(cur, """
            SELECT activity_row_id, activity_key, test_name, canonical_test_name,
                   test_name_recognised, cpt_codes_json, content_hash,
                   effective_from, run_id AS source_run_id
              FROM reference.evicore_care_activity
             WHERE is_current=1
        """)
        rules = rows_as_dicts(cur, """
            SELECT rule_row_id, rule_key, condition_key, activity_key, condition_name,
                   test_name, cpt_codes_json, start_week, end_week, timing_text,
                   frequency, qualifier, section_id, policy_code, source_page,
                   source_quote, guideline_version, source_blob_path, content_hash,
                   effective_from, run_id AS source_run_id
              FROM reference.evicore_condition_care_rule
             WHERE is_current=1
        """)

        condition_rows = [(
            run_id, r["condition_row_id"], str(r["condition_key"]), r["condition_name"],
            normalize_text(r["condition_name"]), r["condition_category"], r["definition_or_trigger"],
            r["diagnosis_codes_json"], r["section_id"], r["policy_code"], r["source_page"],
            r["source_quote"], r["guideline_version"], r["source_blob_path"], r["content_hash"],
            r["effective_from"], r["source_run_id"],
        ) for r in conditions]
        executemany(cur, """
            INSERT INTO graph.ac_source_condition(
                run_id, condition_row_id, condition_key, condition_name, normalized_condition_name,
                condition_category, definition_or_trigger, diagnosis_codes_json, section_id, policy_code,
                source_page, source_quote, guideline_version, source_blob_path, content_hash,
                source_effective_from, source_run_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, condition_rows)

        activity_rows = []
        for r in activities:
            codes_json, _ = normalize_codes(r["cpt_codes_json"])
            activity_rows.append((
                run_id, r["activity_row_id"], str(r["activity_key"]), r["test_name"],
                r["canonical_test_name"], r["test_name_recognised"], r["cpt_codes_json"],
                codes_json, r["content_hash"], r["effective_from"], r["source_run_id"],
            ))
        executemany(cur, """
            INSERT INTO graph.ac_source_activity(
                run_id, activity_row_id, activity_key, test_name, canonical_test_name,
                test_name_recognised, cpt_codes_json, normalized_cpt_codes_json,
                content_hash, source_effective_from, source_run_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?)
        """, activity_rows)

        rule_rows = []
        for r in rules:
            codes_json, _ = normalize_codes(r["cpt_codes_json"])
            rule_rows.append((
                run_id, r["rule_row_id"], str(r["rule_key"]), str(r["condition_key"]) if r["condition_key"] else None,
                str(r["activity_key"]) if r["activity_key"] else None, r["condition_name"],
                normalize_text(r["condition_name"]), r["test_name"], r["cpt_codes_json"], codes_json,
                r["start_week"], r["end_week"], r["timing_text"], r["frequency"], r["qualifier"],
                r["section_id"], r["policy_code"], r["source_page"], r["source_quote"],
                r["guideline_version"], r["source_blob_path"], r["content_hash"], r["effective_from"], r["source_run_id"],
            ))
        executemany(cur, """
            INSERT INTO graph.ac_source_rule(
                run_id, rule_row_id, rule_key, original_condition_key, activity_key,
                condition_name, normalized_condition_name, test_name, cpt_codes_json,
                normalized_cpt_codes_json, start_week, end_week, timing_text, frequency,
                qualifier, section_id, policy_code, source_page, source_quote,
                guideline_version, source_blob_path, content_hash, source_effective_from, source_run_id
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """, rule_rows)

        # Build lookup maps in Python so resolution rules are explicit and auditable.
        by_key = {str(r["condition_key"]): r for r in conditions}
        by_name_section = {}
        for r in conditions:
            k = (normalize_text(r["condition_name"]), normalize_text(r["section_id"]))
            by_name_section.setdefault(k, []).append(r)

        reconciliation = []
        unresolved = []
        for r in rules:
            original_key = str(r["condition_key"]) if r["condition_key"] else ""
            resolved = None
            method = ""
            candidates = []
            if original_key and original_key in by_key:
                resolved = by_key[original_key]
                method = "EXACT_CURRENT_KEY"
                candidates = [resolved]
            else:
                k = (normalize_text(r["condition_name"]), normalize_text(r["section_id"]))
                candidates = by_name_section.get(k, [])
                if len(candidates) == 1:
                    resolved = candidates[0]
                    method = "NORMALIZED_NAME_AND_SECTION_UNIQUE"

            if resolved is not None:
                status = "RESOLVED"
                resolved_key = str(resolved["condition_key"])
            else:
                status = "AMBIGUOUS" if len(candidates) > 1 else "UNRESOLVED"
                resolved_key = None
                unresolved.append((r, status, len(candidates)))

            reconciliation.append((
                run_id, str(r["rule_key"]), original_key or None, resolved_key,
                method or "NO_SAFE_MATCH", len(candidates), status,
                r["condition_name"], r["section_id"],
            ))

        executemany(cur, """
            INSERT INTO graph.ac_rule_condition_reconciliation(
                run_id, rule_key, original_condition_key, resolved_condition_key,
                resolution_method, candidate_count, resolution_status,
                original_condition_name, section_id
            ) VALUES (?,?,?,?,?,?,?,?,?)
        """, reconciliation)

        for r, status, candidate_count in unresolved:
            cur.execute("""
                INSERT INTO graph.ac_validation_issue(run_id,severity,issue_type,object_type,object_key,details)
                VALUES (?, 'ERROR', 'RULE_CONDITION_RECONCILIATION_FAILED', 'RULE', ?, ?)
            """, run_id, str(r["rule_key"]),
                f"{status}; condition={r['condition_name']}; section={r['section_id']}; candidates={candidate_count}")

        cur.execute("""
            UPDATE graph.ac_pipeline_run
               SET source_condition_count=?, source_rule_count=?, source_activity_count=?,
                   unresolved_rule_count=?, updated_at=SYSUTCDATETIME()
             WHERE run_id=?
        """, len(conditions), len(rules), len(activities), len(unresolved), run_id)

        conn.commit()
        print_count("Current condition rows snapshotted", len(conditions))
        print_count("Current care rules snapshotted", len(rules))
        print_count("Current activities snapshotted", len(activities))
        stale_fixed = sum(1 for x in reconciliation if x[4] == "NORMALIZED_NAME_AND_SECTION_UNIQUE")
        print_count("Stale rule condition keys safely reconciled", stale_fixed)
        print_count("Unresolved or ambiguous rule condition links", len(unresolved))

        if unresolved:
            raise RuntimeError(
                "Fail-closed: at least one care rule could not be reconciled to exactly one current condition. "
                "Review graph.ac_validation_issue and graph.ac_rule_condition_reconciliation."
            )

        cur = conn.cursor()
        finish_stage(cur, run_id, "SNAPSHOT_RECONCILE_COMPLETE")
        conn.commit()
        print("PASS: source snapshot and rule-condition reconciliation complete.")
    except Exception as exc:
        fail_run(conn, run_id, stage, exc)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
