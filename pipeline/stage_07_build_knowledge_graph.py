#!/usr/bin/env python3
"""Load SQL Server native graph nodes and edges from reconciled all-condition data."""
from __future__ import annotations

import argparse

from graphdb_common import add_connection_args, connect, fail_run, finish_stage, new_run_id, start_run


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--run-id", required=True)
    return p.parse_args()


def main():
    args = parse_args()
    run_id = new_run_id(args.run_id)
    stage = "BUILD_NATIVE_GRAPH"
    conn = connect(args)
    try:
        cur = conn.cursor()
        start_run(cur, run_id, stage)
        unresolved = cur.execute("SELECT COUNT(*) FROM graph.ac_rule_condition_reconciliation WHERE run_id=? AND resolution_status<>'RESOLVED'", run_id).fetchone()[0]
        if unresolved:
            raise RuntimeError("Fail-closed: unresolved rule-condition links exist.")

        # Delete this run only. Edges first.
        for table in [
            "ac_condition_has_rule_edge", "ac_rule_has_activity_edge", "ac_rule_from_section_edge", "ac_source_maps_to_canonical_edge",
            "ac_rule_node", "ac_activity_node", "ac_section_node", "ac_canonical_condition_node", "ac_condition_node",
        ]:
            cur.execute(f"DELETE FROM graph.{table} WHERE run_id=?", run_id)

        cur.execute("""
            INSERT INTO graph.ac_condition_node(run_id,condition_key,condition_name,condition_category,section_id,semantic_type)
            SELECT c.run_id,c.condition_key,c.condition_name,c.condition_category,c.section_id,s.semantic_type
              FROM graph.ac_source_condition c
              LEFT JOIN graph.ac_condition_semantics s ON s.run_id=c.run_id AND s.condition_key=c.condition_key
             WHERE c.run_id=?
        """, run_id)

        cur.execute("""
            INSERT INTO graph.ac_canonical_condition_node(run_id,canonical_condition_code,canonical_condition_name,canonical_family,mapping_status)
            SELECT run_id,canonical_condition_code,canonical_condition_name,canonical_family,mapping_status
              FROM graph.ac_canonical_condition
             WHERE run_id=?
        """, run_id)

        cur.execute("""
            INSERT INTO graph.ac_activity_node(run_id,activity_key,test_name,canonical_test_name,cpt_codes_json)
            SELECT run_id,activity_key,test_name,canonical_test_name,normalized_cpt_codes_json
              FROM graph.ac_source_activity
             WHERE run_id=?
        """, run_id)

        cur.execute("""
            INSERT INTO graph.ac_rule_node(
                run_id,rule_key,condition_key,activity_key,test_name,normalized_activity_name,
                start_week,end_week,timing_text,frequency,qualifier,source_page,section_id,policy_code
            )
            SELECT r.run_id,r.rule_key,rc.resolved_condition_key,r.activity_key,r.test_name,n.normalized_activity_name,
                   r.start_week,r.end_week,r.timing_text,r.frequency,r.qualifier,r.source_page,r.section_id,r.policy_code
              FROM graph.ac_source_rule r
              JOIN graph.ac_rule_condition_reconciliation rc
                ON rc.run_id=r.run_id AND rc.rule_key=r.rule_key AND rc.resolution_status='RESOLVED'
              JOIN graph.ac_rule_normalized n
                ON n.run_id=r.run_id AND n.rule_key=r.rule_key
             WHERE r.run_id=?
        """, run_id)

        cur.execute("""
            INSERT INTO graph.ac_section_node(run_id,section_node_key,section_id,policy_code,source_page,guideline_version)
            SELECT ?, CONCAT(ISNULL(section_id,''),'|',ISNULL(policy_code,''),'|',ISNULL(CONVERT(VARCHAR(20),source_page),'')),
                   section_id,policy_code,source_page,MAX(guideline_version)
              FROM graph.ac_source_rule
             WHERE run_id=?
             GROUP BY section_id,policy_code,source_page
        """, run_id, run_id)

        # Source condition -> Rule
        cur.execute("""
            INSERT INTO graph.ac_condition_has_rule_edge($from_id,$to_id,run_id,basis)
            SELECT c.$node_id,r.$node_id,?,'RECONCILED_RULE_CONDITION'
              FROM graph.ac_rule_node r
              JOIN graph.ac_condition_node c
                ON c.run_id=r.run_id AND c.condition_key=r.condition_key
             WHERE r.run_id=?
        """, run_id, run_id)

        # Rule -> Activity. Rules with missing/non-current activities are retained as nodes,
        # but the absent activity edge will be surfaced by validation.
        cur.execute("""
            INSERT INTO graph.ac_rule_has_activity_edge($from_id,$to_id,run_id,basis)
            SELECT r.$node_id,a.$node_id,?,'SOURCE_ACTIVITY_KEY'
              FROM graph.ac_rule_node r
              JOIN graph.ac_activity_node a
                ON a.run_id=r.run_id AND a.activity_key=r.activity_key
             WHERE r.run_id=?
        """, run_id, run_id)

        # Rule -> Source section/page
        cur.execute("""
            INSERT INTO graph.ac_rule_from_section_edge($from_id,$to_id,run_id,basis)
            SELECT r.$node_id,s.$node_id,?,'SOURCE_PROVENANCE'
              FROM graph.ac_rule_node r
              JOIN graph.ac_section_node s
                ON s.run_id=r.run_id
               AND ISNULL(s.section_id,'')=ISNULL(r.section_id,'')
               AND ISNULL(s.policy_code,'')=ISNULL(r.policy_code,'')
               AND ISNULL(s.source_page,-1)=ISNULL(r.source_page,-1)
             WHERE r.run_id=?
        """, run_id, run_id)

        # Source condition -> Canonical candidate/approved condition.
        cur.execute("""
            INSERT INTO graph.ac_source_maps_to_canonical_edge($from_id,$to_id,run_id,relationship_type,mapping_status)
            SELECT s.$node_id,c.$node_id,?,m.relationship_type,m.mapping_status
              FROM graph.ac_condition_canonical_map m
              JOIN graph.ac_condition_node s
                ON s.run_id=m.run_id AND s.condition_key=m.condition_key
              JOIN graph.ac_canonical_condition_node c
                ON c.run_id=m.run_id AND c.canonical_condition_code=m.canonical_condition_code
             WHERE m.run_id=?
        """, run_id, run_id)

        finish_stage(cur, run_id, "NATIVE_GRAPH_COMPLETE")
        conn.commit()
        print("PASS: SQL Server native graph nodes and edges loaded under graph.ac_*.")
        print("Existing hypertension graph objects were not modified.")
    except Exception as exc:
        fail_run(conn, run_id, stage, exc)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
