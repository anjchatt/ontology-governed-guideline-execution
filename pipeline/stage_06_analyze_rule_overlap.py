#!/usr/bin/env python3
"""Normalize current care rules and identify real multi-condition overlaps.

The script never suppresses a rule. It classifies overlap candidates so that
priority or clinical override logic can be approved later at the rule level.
"""
from __future__ import annotations

import argparse
import hashlib
from collections import defaultdict

from graphdb_common import (
    add_connection_args, connect, executemany, fail_run, finish_stage,
    new_run_id, normalize_codes, normalize_text, rows_as_dicts, start_run,
)


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--run-id", required=True)
    return p.parse_args()


def digest(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def num_text(v) -> str:
    if v is None:
        return ""
    try:
        return format(float(v), ".4f").rstrip("0").rstrip(".")
    except Exception:
        return str(v)


def main():
    args = parse_args()
    run_id = new_run_id(args.run_id)
    stage = "RULE_OVERLAP_ANALYSIS"
    conn = connect(args)
    try:
        cur = conn.cursor()
        start_run(cur, run_id, stage)
        cur.execute("DELETE FROM graph.ac_rule_overlap WHERE run_id=?", run_id)
        cur.execute("DELETE FROM graph.ac_rule_normalized WHERE run_id=?", run_id)

        unresolved = cur.execute("""
            SELECT COUNT(*) FROM graph.ac_rule_condition_reconciliation
             WHERE run_id=? AND resolution_status <> 'RESOLVED'
        """, run_id).fetchone()[0]
        if unresolved:
            raise RuntimeError("Fail-closed: unresolved rule-condition reconciliation exists. Run and fix stage 02 first.")

        rules = rows_as_dicts(cur, """
            SELECT r.rule_key, rc.resolved_condition_key, r.activity_key, r.condition_name,
                   r.test_name, r.cpt_codes_json, r.normalized_cpt_codes_json,
                   r.start_week, r.end_week, r.timing_text, r.frequency, r.qualifier,
                   a.canonical_test_name, a.test_name_recognised, a.test_name AS activity_source_name
              FROM graph.ac_source_rule r
              JOIN graph.ac_rule_condition_reconciliation rc
                ON rc.run_id=r.run_id AND rc.rule_key=r.rule_key AND rc.resolution_status='RESOLVED'
              LEFT JOIN graph.ac_source_activity a
                ON a.run_id=r.run_id AND a.activity_key=r.activity_key
             WHERE r.run_id=?
        """, run_id)
        if not rules:
            raise RuntimeError("No reconciled rules found for this run.")

        normalized_rows = []
        enriched = []
        for r in rules:
            canonical_activity = r.get("canonical_test_name")
            recognized = bool(r.get("test_name_recognised"))
            activity_name = canonical_activity if recognized and canonical_activity else (r.get("test_name") or r.get("activity_source_name") or "")
            activity_name_norm = normalize_text(activity_name)
            codes_json, _ = normalize_codes(r.get("cpt_codes_json"))
            timing = normalize_text(r.get("timing_text"))
            frequency = normalize_text(r.get("frequency"))
            qualifier = normalize_text(r.get("qualifier"))
            start_week = num_text(r.get("start_week"))
            end_week = num_text(r.get("end_week"))
            rule_sig = digest(activity_name_norm, codes_json, start_week, end_week, timing, frequency, qualifier)
            activity_cpt_sig = digest(activity_name_norm, codes_json)
            row = (
                run_id, str(r["rule_key"]), str(r["resolved_condition_key"]), activity_name_norm,
                codes_json, timing or None, frequency or None, qualifier or None,
                rule_sig, activity_cpt_sig,
            )
            normalized_rows.append(row)
            enriched.append({
                **r,
                "activity_norm": activity_name_norm,
                "codes_norm": codes_json,
                "timing_norm": timing,
                "frequency_norm": frequency,
                "qualifier_norm": qualifier,
                "start_norm": start_week,
                "end_norm": end_week,
                "rule_sig": rule_sig,
                "activity_cpt_sig": activity_cpt_sig,
            })

        executemany(cur, """
            INSERT INTO graph.ac_rule_normalized(
                run_id,rule_key,resolved_condition_key,normalized_activity_name,
                normalized_cpt_codes_json,normalized_timing_text,normalized_frequency,
                normalized_qualifier,rule_signature,activity_cpt_signature
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """, normalized_rows)

        by_activity = defaultdict(list)
        for r in enriched:
            by_activity[r["activity_norm"]].append(r)

        overlap_rows = []
        seen = set()
        for activity, group in by_activity.items():
            group = sorted(group, key=lambda x: str(x["rule_key"]))
            for i in range(len(group)):
                for j in range(i + 1, len(group)):
                    a, b = group[i], group[j]
                    if str(a["resolved_condition_key"]) == str(b["resolved_condition_key"]):
                        continue
                    pair = (str(a["rule_key"]), str(b["rule_key"]))
                    if pair in seen:
                        continue
                    seen.add(pair)
                    if a["rule_sig"] == b["rule_sig"]:
                        overlap_type = "EXACT_RULE_SIGNATURE"
                        resolution = "MERGE_PRESENTATION_CANDIDATE"
                        review = 1
                    elif a["activity_cpt_sig"] == b["activity_cpt_sig"]:
                        overlap_type = "SAME_ACTIVITY_AND_CPT_DIFFERENT_SCHEDULE_OR_QUALIFIER"
                        resolution = "RULE_INTERACTION_REVIEW_REQUIRED"
                        review = 1
                    else:
                        overlap_type = "SAME_ACTIVITY_DIFFERENT_CPT_SET"
                        resolution = "KEEP_BOTH_UNLESS_CLINICALLY_REVIEWED"
                        review = 1
                    details = (
                        f"rule1={a['condition_name']} | start={a['start_norm']} | end={a['end_norm']} | "
                        f"freq={a['frequency_norm']} | qual={a['qualifier_norm']} | cpt={a['codes_norm']} || "
                        f"rule2={b['condition_name']} | start={b['start_norm']} | end={b['end_norm']} | "
                        f"freq={b['frequency_norm']} | qual={b['qualifier_norm']} | cpt={b['codes_norm']}"
                    )
                    overlap_rows.append((
                        run_id, str(a["rule_key"]), str(b["rule_key"]),
                        str(a["resolved_condition_key"]), str(b["resolved_condition_key"]),
                        activity, overlap_type, resolution, review, details[:2000],
                    ))

        executemany(cur, """
            INSERT INTO graph.ac_rule_overlap(
                run_id,rule_key_1,rule_key_2,condition_key_1,condition_key_2,
                normalized_activity_name,overlap_type,suggested_resolution,review_required,details
            ) VALUES (?,?,?,?,?,?,?,?,?,?)
        """, overlap_rows)

        cur.execute("UPDATE graph.ac_pipeline_run SET overlap_count=?, updated_at=SYSUTCDATETIME() WHERE run_id=?", len(overlap_rows), run_id)
        finish_stage(cur, run_id, "RULE_OVERLAP_ANALYSIS_COMPLETE")
        conn.commit()

        exact = sum(1 for r in overlap_rows if r[6] == "EXACT_RULE_SIGNATURE")
        same_cpt_diff = sum(1 for r in overlap_rows if r[6] == "SAME_ACTIVITY_AND_CPT_DIFFERENT_SCHEDULE_OR_QUALIFIER")
        diff_cpt = sum(1 for r in overlap_rows if r[6] == "SAME_ACTIVITY_DIFFERENT_CPT_SET")
        print(f"PASS: normalized rules: {len(normalized_rows)}")
        print(f"Cross-condition overlap pairs: {len(overlap_rows)}")
        print(f"Exact rule-signature candidates: {exact}")
        print(f"Same activity+CPT but different schedule/qualifier: {same_cpt_diff}")
        print(f"Same activity but different CPT set: {diff_cpt}")
        print("No rule was suppressed or assigned a new clinical priority.")
    except Exception as exc:
        fail_run(conn, run_id, stage, exc)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
