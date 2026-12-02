#!/usr/bin/env python3
"""Build conservative canonical-condition candidates inside graph schema.

This stage deliberately does not merge all source condition names. It creates
one source-context-preserving candidate for every current condition, then
applies only a small set of explicitly reviewed seed mappings for the existing
Diabetes, Hypertension, and Obesity baseline.
"""
from __future__ import annotations

import argparse
import hashlib

from graphdb_common import (
    add_connection_args, connect, executemany, fail_run, finish_stage,
    new_run_id, normalize_text, rows_as_dicts, start_run,
)


def parse_args():
    p = argparse.ArgumentParser()
    add_connection_args(p)
    p.add_argument("--run-id", required=True)
    return p.parse_args()


def semantic_type(category: str, name: str) -> tuple[str, bool, str]:
    c = normalize_text(category)
    n = normalize_text(name)

    category_map = {
        "exposure": "EXPOSURE",
        "screening": "SCREENING_STATE",
        "imaging trigger": "IMAGING_TRIGGER",
        "demographic risk": "DEMOGRAPHIC_RISK",
        "lifestyle related risk": "LIFESTYLE_RISK",
        "pregnancy confirmation": "PREGNANCY_CONFIRMATION",
        "previous pregnancy related risk": "HISTORY_OR_PRIOR_RISK",
        "prior pregnancy risk": "HISTORY_OR_PRIOR_RISK",
        "current pregnancy related risk": "CURRENT_PREGNANCY_RISK",
        "health condition related risk": "HEALTH_CONDITION_RISK",
        "pregnancy risk": "PREGNANCY_RISK",
        "trauma": "TRAUMA",
        "infection": "INFECTION",
        "maternal infections": "INFECTION",
        "fetal condition": "FETAL_CONDITION_OR_FINDING",
        "maternal condition": "MATERNAL_CONDITION_OR_FINDING",
        "pregnancy complication": "PREGNANCY_COMPLICATION",
        "pregnancy condition": "PREGNANCY_CONDITION",
        "amniotic fluid abnormality": "AMNIOTIC_FLUID_CONDITION",
        "placental/cord abnormality": "PLACENTAL_OR_CORD_CONDITION",
        "high-risk indication": "HIGH_RISK_INDICATION",
    }
    if not c:
        return "CONTEXT_OR_RULE_TRIGGER", True, "Blank source category. Context preserved for review."
    st = category_map.get(c, "SOURCE_CLINICAL_CONCEPT")

    # These are clearly result/trigger phrases rather than stable disease names.
    trigger_patterns = [
        "absence of ", "not planned", "not already performed", "bpp <=", "bpp ≤",
        "fails to visualize", "suspected worsening", "if ", "high risk cases before",
    ]
    if any(p in n for p in trigger_patterns):
        return "CONTEXT_OR_RULE_TRIGGER", True, "Name behaves like a state, result, qualifier, or trigger."

    return st, False, "Source category used only as a semantic class, not as clinical precedence."


# Only mappings that we already reviewed in the earlier three-condition work
# are marked as baseline-approved. Everything else remains pending review.
APPROVED_SEEDS = {
    ("current chronic hypertension not on medication", "ob-9.8"): ("HTN_CHRONIC_NO_MED", "Current Chronic Hypertension not on Medication", "HYPERTENSION"),
    ("current chronic hypertension on medication", "ob-9.8"): ("HTN_CHRONIC_ON_MED", "Current Chronic Hypertension on Medication", "HYPERTENSION"),
    ("gestational hypertension (gh, preeclampsia, toxemia)", "ob-9.8"): ("HTN_GESTATIONAL", "Gestational Hypertension / Preeclampsia / Toxemia", "HYPERTENSION"),
    ("pre-gestational or early diagnosed diabetes", "ob-9.6"): ("DIABETES_PRE_GESTATIONAL", "Pre-Gestational or Early Diagnosed Diabetes", "DIABETES"),
    ("gestational diabetes - diet-controlled (gdm-a1)", "ob-9.7"): ("DIABETES_GDM_A1", "Gestational Diabetes - Diet-Controlled (GDM-A1)", "DIABETES"),
    ("gestational diabetes on medications (gdm-a2)", "ob-9.7"): ("DIABETES_GDM_A2", "Gestational Diabetes on Medications (GDM-A2)", "DIABETES"),
    ("pre-pregnancy bmi >=30 kg/m2", "ob-9.3"): ("OBESITY_BASELINE", "Pre-pregnancy BMI >=30 kg/m2", "OBESITY"),
    ("pre-pregnancy bmi ≥30 kg/m2", "ob-9.3"): ("OBESITY_BASELINE", "Pre-pregnancy BMI >=30 kg/m2", "OBESITY"),
    ("class i obesity (bmi 30-34.9)", "ob-9.3"): ("OBESITY_CLASS_I", "Class I Obesity (BMI 30-34.9)", "OBESITY"),
    ("class ii obesity (bmi 35-39.9)", "ob-9.3"): ("OBESITY_CLASS_II", "Class II Obesity (BMI 35-39.9)", "OBESITY"),
    ("class iii obesity (bmi >=40)", "ob-9.3"): ("OBESITY_CLASS_III", "Class III Obesity (BMI >=40)", "OBESITY"),
    ("class iii obesity (bmi ≥40)", "ob-9.3"): ("OBESITY_CLASS_III", "Class III Obesity (BMI >=40)", "OBESITY"),
}


def safe_source_code(condition_name: str, section_id: str, semantic: str) -> str:
    payload = "|".join([normalize_text(condition_name), normalize_text(section_id), semantic])
    return "SRC_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20].upper()


def main():
    args = parse_args()
    run_id = new_run_id(args.run_id)
    stage = "CANONICAL_CANDIDATES"
    conn = connect(args)
    try:
        cur = conn.cursor()
        start_run(cur, run_id, stage)
        for table in ["ac_family_priority", "ac_condition_family_member", "ac_condition_family", "ac_condition_canonical_map", "ac_canonical_condition", "ac_condition_semantics"]:
            cur.execute(f"DELETE FROM graph.{table} WHERE run_id=?", run_id)

        conditions = rows_as_dicts(cur, """
            SELECT condition_key, condition_name, condition_category, section_id, policy_code,
                   definition_or_trigger, source_page
              FROM graph.ac_source_condition
             WHERE run_id=?
             ORDER BY condition_name, section_id, source_page
        """, run_id)
        if not conditions:
            raise RuntimeError("No graph.ac_source_condition rows found for this run. Run stage 02 first.")

        families = [
            (run_id, "DIABETES", "Diabetes", "VALIDATED_PRIORITY_FAMILY"),
            (run_id, "HYPERTENSION", "Hypertensive disorders", "VALIDATED_PRIORITY_FAMILY"),
            (run_id, "OBESITY", "Obesity", "VALIDATED_PRIORITY_FAMILY"),
        ]
        executemany(cur, "INSERT INTO graph.ac_condition_family(run_id,family_code,family_name,family_type) VALUES (?,?,?,?)", families)
        priorities = [
            (run_id, "DIABETES", 1, "OVERLAPPING_RULES_ONLY", "APPROVED_BASELINE", "Diabetes is evaluated first only for validated overlapping-rule behavior. It does not delete other active conditions."),
            (run_id, "HYPERTENSION", 2, "OVERLAPPING_RULES_ONLY", "APPROVED_BASELINE", "Hypertension remains active with Diabetes and precedes overlapping Obesity rules where previously validated."),
            (run_id, "OBESITY", 3, "OVERLAPPING_RULES_ONLY", "APPROVED_BASELINE", "Keep non-duplicate Obesity rules. Do not suppress the whole Obesity plan."),
        ]
        executemany(cur, "INSERT INTO graph.ac_family_priority(run_id,family_code,priority_rank,applies_to,status,note) VALUES (?,?,?,?,?,?)", priorities)

        semantics_rows = []
        canonical_rows = {}
        map_rows = []
        family_rows = []

        for c in conditions:
            st, review_semantic, note = semantic_type(c["condition_category"], c["condition_name"])
            condition_key = str(c["condition_key"])
            semantics_rows.append((run_id, condition_key, st, "SOURCE_CATEGORY_PLUS_CONSERVATIVE_HEURISTIC", int(review_semantic), note))

            seed_key = (normalize_text(c["condition_name"]), normalize_text(c["section_id"]))
            seed = APPROVED_SEEDS.get(seed_key)
            if seed:
                code, cname, family = seed
                canonical_rows[code] = (
                    run_id, code, cname, family, None,
                    "APPROVED_BASELINE", "APPROVED_BASELINE", "LEGACY_3CONDITION_VALIDATION",
                    "Approved seed from the previously validated Diabetes, Hypertension, and Obesity baseline."
                )
                map_rows.append((run_id, condition_key, code, "EXACT_SOURCE_TO_CANONICAL", "APPROVED_BASELINE", "EXACT_NAME_AND_SECTION_SEED", 0, None))
                family_rows.append((run_id, condition_key, family, "APPROVED_BASELINE", "EXACT_NAME_AND_SECTION_SEED", 0, None))
            else:
                # Context-preserving candidate. This is deliberately not an alias/synonym merge.
                code = safe_source_code(c["condition_name"], c["section_id"], st)
                canonical_rows[code] = (
                    run_id, code, c["condition_name"], None, None,
                    "PENDING_REVIEW", "PENDING_REVIEW", "SOURCE_CONTEXT_PRESERVED",
                    "No clinical synonym/subtype merge was applied automatically."
                )
                map_rows.append((run_id, condition_key, code, "SOURCE_CONTEXT_CANDIDATE", "PENDING_REVIEW", "SOURCE_CONTEXT_PRESERVED", 1, "Review before serving as a canonical clinical concept."))

        executemany(cur, """
            INSERT INTO graph.ac_condition_semantics(run_id,condition_key,semantic_type,semantic_method,review_required,note)
            VALUES (?,?,?,?,?,?)
        """, semantics_rows)
        executemany(cur, """
            INSERT INTO graph.ac_canonical_condition(
                run_id,canonical_condition_code,canonical_condition_name,canonical_family,subtype,
                mapping_status,clinical_review_status,source_of_decision,note
            ) VALUES (?,?,?,?,?,?,?,?,?)
        """, list(canonical_rows.values()))
        executemany(cur, """
            INSERT INTO graph.ac_condition_canonical_map(
                run_id,condition_key,canonical_condition_code,relationship_type,mapping_status,mapping_method,review_required,note
            ) VALUES (?,?,?,?,?,?,?,?)
        """, map_rows)
        executemany(cur, """
            INSERT INTO graph.ac_condition_family_member(
                run_id,condition_key,family_code,membership_status,mapping_method,review_required,note
            ) VALUES (?,?,?,?,?,?,?)
        """, family_rows)

        # Surface known contexts that must not be naively merged by name.
        cur.execute("""
            INSERT INTO graph.ac_validation_issue(run_id,severity,issue_type,object_type,object_key,details)
            SELECT ?, 'WARN', 'SAME_NORMALIZED_NAME_MULTIPLE_SOURCE_CONTEXTS', 'CONDITION_NAME', normalized_condition_name,
                   CONCAT('occurrences=', COUNT(*), '; sections=', COUNT(DISTINCT ISNULL(section_id,'')))
              FROM graph.ac_source_condition
             WHERE run_id=?
             GROUP BY normalized_condition_name
            HAVING COUNT(*) > 1
        """, run_id, run_id)

        # Diagnosis-code emptiness is a patient-matching gap, not a source failure.
        cur.execute("""
            INSERT INTO graph.ac_validation_issue(run_id,severity,issue_type,object_type,object_key,details)
            SELECT ?, 'WARN', 'NO_DIAGNOSIS_CODES_IN_SOURCE_CONDITION', 'CONDITION', condition_key,
                   'Patient detection must come from a separate governed patient-match configuration.'
              FROM graph.ac_source_condition
             WHERE run_id=?
               AND (diagnosis_codes_json IS NULL OR LTRIM(RTRIM(diagnosis_codes_json)) IN ('','[]'))
        """, run_id, run_id)

        finish_stage(cur, run_id, "CANONICAL_CANDIDATES_COMPLETE")
        conn.commit()
        print(f"PASS: {len(conditions)} source conditions received a context-preserving canonical mapping candidate.")
        print(f"Approved baseline canonical mappings: {sum(1 for r in map_rows if r[4] == 'APPROVED_BASELINE')}")
        print("No broad synonym/subtype collapsing was performed automatically.")
    except Exception as exc:
        fail_run(conn, run_id, stage, exc)
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    main()
