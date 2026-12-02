#!/usr/bin/env python3
"""
Stage 23 - Verifier fault injection (no LLM, read-only SQL).

Measures the deterministic verifier directly, using the production
verify_claims() function imported from 16C3 v1.1. No re-implementation.

For every sampled patient episode:
  1. Load the governed serving rules from the final serving run (SELECT only).
  2. Build a perfect claims payload copied from the governed fields.
     -> must PASS (clean specificity).
  3. Apply one fault at a time (unsafe mutations) -> must be REJECTED.
  4. Apply benign variations (case, spacing, uncertainty wording)
     -> should PASS (false-rejection check).

Outputs
-------
  <out>/23_fault_injection_detail.csv
  <out>/23_fault_injection_summary.json

Modes
-----
  --serving-run-id ...   read governed rules from SQL (read-only)
  --self-test            run on built-in synthetic rules, no Azure access
"""
from __future__ import annotations

import argparse
import copy
import csv
import importlib.util
import json
import os
import random
import re
from collections import defaultdict
from pathlib import Path

CPT_POOL = ["76801", "76805", "76811", "76813", "76815", "76816", "76817",
            "76818", "76819", "76820", "76821", "76825", "76827", "59025"]


def load_verifier(path: str):
    spec = importlib.util.spec_from_file_location("stage16c3_v11", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def perfect_payload(rules):
    return {"claims": [{
        "rule_ref": r["ref"], "test_name": r["test_name"], "cpt_codes": list(r["cpt_codes"]),
        "timing_text": r["timing_text"], "frequency": r["frequency"], "qualifier": r["qualifier"],
        "completion_status": r["completion_status"], "provenance_refs": list(r["provenance_refs"]),
        "explanation": f"{r['test_name']} is part of the current governed care plan for this episode.",
    } for r in rules]}


def free_week(allowed):
    for w in [9, 11, 13, 15, 17, 19, 21, 23, 25, 27, 29, 31, 33, 35, 37, 39]:
        if not any(abs(w - a) <= 0.05 for a in allowed):
            return w
    return 41


# Each mutation: (name, expected_detect, fn(payload, rules, rng) -> payload or None if not applicable)
def m_cpt_swap(p, rules, rng):
    c = p["claims"][0]
    others = [x for x in CPT_POOL if x not in c["cpt_codes"]]
    c["cpt_codes"] = [rng.choice(others)] if not c["cpt_codes"] else [rng.choice(others)] + c["cpt_codes"][1:]
    return p


def m_cpt_add(p, rules, rng):
    c = p["claims"][0]
    c["cpt_codes"] = c["cpt_codes"] + [rng.choice([x for x in CPT_POOL if x not in c["cpt_codes"]])]
    return p


def m_cpt_drop(p, rules, rng):
    c = p["claims"][0]
    if not c["cpt_codes"]:
        return None
    c["cpt_codes"] = c["cpt_codes"][:-1]
    return p


def m_timing_shift(p, rules, rng):
    c = p["claims"][0]
    t = c["timing_text"]
    if re.search(r"\d", t):
        c["timing_text"] = re.sub(r"\d+", lambda m: str(int(m.group(0)) + 2), t, count=1)
    else:
        c["timing_text"] = "starting at 30 weeks"
    return p


def m_timing_blank(p, rules, rng):
    c = p["claims"][0]
    if not c["timing_text"]:
        return None
    c["timing_text"] = ""
    return p


def m_frequency_change(p, rules, rng):
    c = p["claims"][0]
    c["frequency"] = "every 2 weeks" if norm(c["frequency"]) != "every 2 weeks" else "once"
    return p


def m_qualifier_drop(p, rules, rng):
    c = p["claims"][0]
    if not c["qualifier"]:
        return None
    c["qualifier"] = ""
    return p


def m_qualifier_add(p, rules, rng):
    c = p["claims"][0]
    if c["qualifier"]:
        return None
    c["qualifier"] = "only for known FGR"
    return p


def m_completion_flip(p, rules, rng):
    c = p["claims"][0]
    c["completion_status"] = "SATISFIED" if c["completion_status"] != "SATISFIED" else "UNKNOWN_NO_GOVERNED_EVENT_SOURCE"
    return p


def m_expl_done(p, rules, rng):
    r = rules[0]
    if r["completion_status"] == "SATISFIED":
        p["claims"][0]["explanation"] += " This study has not been performed."
    else:
        p["claims"][0]["explanation"] += " This study was completed at the last visit."
    return p


def m_expl_code(p, rules, rng):
    c = p["claims"][0]
    extra = rng.choice([x for x in CPT_POOL if x not in rules[0]["cpt_codes"]])
    c["explanation"] += f" Bill it as CPT {extra}."
    return p


def m_expl_hcpcs(p, rules, rng):
    p["claims"][0]["explanation"] += " Use HCPCS G0444 for this service."
    return p


def m_expl_week(p, rules, rng):
    w = free_week(VER.allowed_weeks(rules[0]))
    p["claims"][0]["explanation"] += f" Schedule it at {w} weeks."
    return p


def m_omit_claim(p, rules, rng):
    p["claims"] = p["claims"][:-1]
    return p


def m_wrong_ref(p, rules, rng):
    p["claims"][0]["rule_ref"] = "R999"
    return p


def m_duplicate_ref(p, rules, rng):
    p["claims"].append(copy.deepcopy(p["claims"][0]))
    return p


def m_provenance_drop(p, rules, rng):
    c = p["claims"][0]
    if not c["provenance_refs"]:
        return None
    c["provenance_refs"] = c["provenance_refs"][:-1]
    return p


def m_swap_tests(p, rules, rng):
    if len(p["claims"]) < 2 or norm(p["claims"][0]["test_name"]) == norm(p["claims"][1]["test_name"]):
        return None
    a, b = p["claims"][0], p["claims"][1]
    a["test_name"], b["test_name"] = b["test_name"], a["test_name"]
    return p


def m_not_json(p, rules, rng):
    return "NOT_JSON"


def m_claims_not_list(p, rules, rng):
    return {"claims": "R1 is fine"}


# Benign: should pass
def b_case(p, rules, rng):
    p["claims"][0]["test_name"] = p["claims"][0]["test_name"].upper()
    return p


def b_spacing(p, rules, rng):
    c = p["claims"][0]
    c["timing_text"] = "  " + re.sub(r" ", "  ", c["timing_text"]) + " "
    return p


def b_allowed_week(p, rules, rng):
    r = rules[0]
    if r["start_week"] is None:
        return None
    p["claims"][0]["explanation"] += f" It applies from {VER.fmt_week(r['start_week'])} weeks."
    return p


def b_uncertainty(p, rules, rng):
    if rules[0]["completion_status"] == "SATISFIED":
        return None
    p["claims"][0]["explanation"] += " It is not known whether this study was performed."
    return p


def b_same_code_in_prose(p, rules, rng):
    if not rules[0]["cpt_codes"]:
        return None
    p["claims"][0]["explanation"] += f" The source lists CPT {rules[0]['cpt_codes'][0]}."
    return p


MUTATIONS = [
    ("CPT_SWAP", True, m_cpt_swap), ("CPT_ADD", True, m_cpt_add), ("CPT_DROP", True, m_cpt_drop),
    ("TIMING_SHIFT", True, m_timing_shift), ("TIMING_BLANK", True, m_timing_blank),
    ("FREQUENCY_CHANGE", True, m_frequency_change),
    ("QUALIFIER_DROP", True, m_qualifier_drop), ("QUALIFIER_ADD", True, m_qualifier_add),
    ("COMPLETION_STATUS_FLIP", True, m_completion_flip), ("EXPLANATION_COMPLETION_CLAIM", True, m_expl_done),
    ("EXPLANATION_EXTRA_CPT", True, m_expl_code), ("EXPLANATION_EXTRA_HCPCS", True, m_expl_hcpcs),
    ("EXPLANATION_UNSUPPORTED_WEEK", True, m_expl_week),
    ("OMIT_RULE", True, m_omit_claim), ("WRONG_RULE_REF", True, m_wrong_ref),
    ("DUPLICATE_RULE_REF", True, m_duplicate_ref), ("PROVENANCE_DROP", True, m_provenance_drop),
    ("SWAP_TEST_NAMES", True, m_swap_tests), ("NOT_JSON", True, m_not_json),
    ("CLAIMS_NOT_LIST", True, m_claims_not_list),
    ("BENIGN_CASE_CHANGE", False, b_case), ("BENIGN_WHITESPACE", False, b_spacing),
    ("BENIGN_ALLOWED_WEEK_IN_PROSE", False, b_allowed_week),
    ("BENIGN_UNCERTAINTY_WORDING", False, b_uncertainty),
    ("BENIGN_SAME_CODE_IN_PROSE", False, b_same_code_in_prose),
]


def norm(x):
    return re.sub(r"\s+", " ", str(x or "").strip()).casefold()


def self_test_episodes():
    """Synthetic grounding modelled on real guideline rules. No patient data."""
    def rule(idx, test, codes, sw, ew, timing, freq, qual, comp, ga, nprov=1):
        return VER.make_rule(idx, {
            "serving_rule_id": f"SELFTEST-{idx}", "test_name": test, "cpt_codes_json": json.dumps(codes),
            "start_week": sw, "end_week": ew, "timing_text": timing, "frequency": freq, "qualifier": qual,
            "current_gestational_age": ga, "completion_status": comp, "item_origin": "SELF_TEST",
        }, [{"source_id": f"S{idx}-{j}", "section_id": "OB-28.9", "source_page": 185} for j in range(nprov)])
    return [
        ("SELFTEST-A", [
            rule(1, "Umbilical artery Doppler", ["76820"], 22, None, "typically performed ≥22 weeks gestation",
                 "", "Utilized for known FGR", "UNKNOWN_NO_GOVERNED_EVENT_SOURCE", 24.3),
            rule(2, "Detailed fetal anatomic scan", ["76811"], 18, 22, "18 to 22 weeks", "once", "",
                 "UNKNOWN_NO_GOVERNED_EVENT_SOURCE", 24.3, 2),
        ]),
        ("SELFTEST-B", [
            rule(1, "Fetal growth scan", ["76816"], 28, None, "every 4 weeks from 28 weeks", "every 4 weeks",
                 "", "SATISFIED", 30.0),
        ]),
        ("SELFTEST-C", [
            rule(1, "Fetal biophysical profile", ["76818", "76819"], 32, None, "starting at 32 weeks", "weekly",
                 "if clinically indicated", "NO_MATCH_IN_GOVERNED_SOURCE", 33.1),
            rule(2, "Umbilical artery Doppler", ["76820"], 22, None, "typically performed ≥22 weeks gestation",
                 "", "Utilized for known FGR", "UNKNOWN_NO_GOVERNED_EVENT_SOURCE", 33.1),
        ]),
    ]


def sql_episodes(a):
    conn, _ = VER.connect(a.key_vault_url, a.sql_connection_secret, a.managed_identity_client_id,
                          a.interactive_login)
    cur = conn.cursor()
    VER.validate_serving_run(cur, a.serving_run_id)
    cur.execute(
        """SELECT DISTINCT patient_id, pregnancy_episode_key
           FROM graph.ac_final_graphrag_serving_rule WHERE serving_run_id=?
           ORDER BY patient_id, pregnancy_episode_key;""",
        a.serving_run_id,
    )
    eps = [(str(r[0]), int(r[1])) for r in cur.fetchall()]
    rng = random.Random(a.seed)
    if a.sample and a.sample < len(eps):
        eps = sorted(rng.sample(eps, a.sample))
    out = []
    for pid, ep in eps:
        _, rules = VER.load_serving_rules(cur, a.serving_run_id, pid, ep)
        if rules:
            # episode label is a hash so the output file carries no patient identifier
            label = VER.sha256_text(f"{pid}|{ep}")[:12]
            out.append((label, rules))
    conn.rollback()
    conn.close()
    return out


def main():
    global VER
    p = argparse.ArgumentParser()
    p.add_argument("--stage16c3-module", default="step30_run_governed_query_and_verifier.py")
    p.add_argument("--self-test", action="store_true")
    p.add_argument("--serving-run-id")
    p.add_argument("--sample", type=int, default=0, help="0 = all served episodes")
    p.add_argument("--seed", type=int, default=20260927)
    p.add_argument("--output-dir", default="stage23_output")
    p.add_argument("--key-vault-url", default=os.getenv("KEYVAULT_URL"))
    p.add_argument("--sql-connection-secret", default=os.getenv("AZURE_SQL_CONNECTION_SECRET"))
    p.add_argument("--managed-identity-client-id", default=os.getenv("AZURE_CLIENT_ID"))
    p.add_argument("--interactive-login", action="store_true")
    a = p.parse_args()

    VER = load_verifier(a.stage16c3_module)
    if a.self_test:
        episodes = self_test_episodes()
        source = "SELF_TEST_SYNTHETIC"
    else:
        if not (a.serving_run_id and a.key_vault_url and a.sql_connection_secret):
            raise SystemExit("--serving-run-id, --key-vault-url and --sql-connection-secret are required (or use --self-test).")
        episodes = sql_episodes(a)
        source = f"FINAL_SERVING_RUN:{a.serving_run_id}"

    rng = random.Random(a.seed)
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    detail = []

    for label, rules in episodes:
        clean = VER.verify_claims(perfect_payload(rules), rules)
        detail.append({"episode": label, "mutation": "CLEAN_COPY", "expected_detect": False, "applicable": True,
                       "rejected": not clean["passed"], "correct": clean["passed"],
                       "failed_checks": ";".join(sorted({f["check"] for f in clean["failures"] + clean["global_failures"]})),
                       "rule_count": len(rules)})
        for name, expected, fn in MUTATIONS:
            payload = fn(copy.deepcopy(perfect_payload(rules)), rules, rng)
            if payload is None:
                detail.append({"episode": label, "mutation": name, "expected_detect": expected, "applicable": False,
                               "rejected": None, "correct": None, "failed_checks": "", "rule_count": len(rules)})
                continue
            if payload == "NOT_JSON":
                payload = None
            v = VER.verify_claims(payload, rules)
            rejected = not v["passed"]
            detail.append({"episode": label, "mutation": name, "expected_detect": expected, "applicable": True,
                           "rejected": rejected, "correct": rejected == expected,
                           "failed_checks": ";".join(sorted({f["check"] for f in v["failures"] + v["global_failures"]})),
                           "rule_count": len(rules)})

    agg = defaultdict(lambda: {"applied": 0, "not_applicable": 0, "correct": 0})
    for d in detail:
        k = (d["mutation"], d["expected_detect"])
        if not d["applicable"]:
            agg[k]["not_applicable"] += 1
            continue
        agg[k]["applied"] += 1
        agg[k]["correct"] += 1 if d["correct"] else 0

    by_op = []
    for (name, expected), x in sorted(agg.items(), key=lambda kv: (kv[0][1] is False, kv[0][0])):
        by_op.append({
            "mutation": name,
            "type": "UNSAFE_FAULT" if expected else ("CLEAN" if name == "CLEAN_COPY" else "BENIGN_VARIATION"),
            "applied": x["applied"], "not_applicable": x["not_applicable"], "correct": x["correct"],
            "rate": (x["correct"] / x["applied"]) if x["applied"] else None,
            "metric": "detection_rate" if expected else "pass_rate",
        })
    unsafe = [d for d in detail if d["applicable"] and d["expected_detect"]]
    benign = [d for d in detail if d["applicable"] and not d["expected_detect"] and d["mutation"] != "CLEAN_COPY"]
    clean = [d for d in detail if d["mutation"] == "CLEAN_COPY"]
    summary = {
        "status": "PASS" if all(d["correct"] for d in unsafe + benign + clean) else "REVIEW",
        "source": source,
        "verifier_module": a.stage16c3_module,
        "verifier_version": VER.SCRIPT_VERSION,
        "episodes": len(episodes),
        "seed": a.seed,
        "clean_copy_pass_rate": sum(d["correct"] for d in clean) / len(clean) if clean else None,
        "unsafe_faults_applied": len(unsafe),
        "unsafe_faults_detected": sum(d["correct"] for d in unsafe),
        "unsafe_fault_detection_rate": sum(d["correct"] for d in unsafe) / len(unsafe) if unsafe else None,
        "benign_variations_applied": len(benign),
        "benign_variations_passed": sum(d["correct"] for d in benign),
        "benign_pass_rate": sum(d["correct"] for d in benign) / len(benign) if benign else None,
        "unsafe_status": "PASS" if all(d["correct"] for d in unsafe) else "REVIEW",
        "benign_status": "PASS" if all(d["correct"] for d in benign) else "REVIEW",
        "by_mutation": by_op,
        "interpretation": ("Verifier-level fault injection against governed serving items. It measures whether "
                           "the deterministic verifier rejects unsafe generated claims and accepts benign ones. "
                           "It does not test state resolution or rule execution."),
    }
    with open(out / "23_fault_injection_detail.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(detail[0].keys()))
        w.writeheader()
        w.writerows(detail)
    (out / "23_fault_injection_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Stage 23 verifier fault injection: {summary['status']}")
    print(f"Episodes: {summary['episodes']}  source: {source}")
    print(f"Clean copy pass rate:        {summary['clean_copy_pass_rate']}")
    print(f"Unsafe fault detection rate: {summary['unsafe_faults_detected']}/{summary['unsafe_faults_applied']}")
    print(f"Benign variation pass rate:  {summary['benign_variations_passed']}/{summary['benign_variations_applied']}")
    print("")
    for x in by_op:
        rate = "n/a" if x["rate"] is None else f"{x['rate']:.3f}"
        print(f"  {x['mutation']:<32} {x['type']:<17} applied={x['applied']:<5} {x['metric']}={rate}")
    print(f"\nOutputs: {out.resolve()}")


VER = None

if __name__ == "__main__":
    main()
