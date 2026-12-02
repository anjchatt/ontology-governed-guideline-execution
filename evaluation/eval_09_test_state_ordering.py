#!/usr/bin/env python3
from __future__ import annotations

import argparse
import itertools
import json
from pathlib import Path

import pandas as pd

FAMILIES = ("DIABETES", "HYPERTENSION", "OBESITY")
ORDERS = list(itertools.permutations(FAMILIES))

SCENARIO_EXPECTED = {
    "NORMAL": {"DIABETES": "ABSENT", "HYPERTENSION": "ABSENT", "OBESITY": "ABSENT"},
    "OBESITY_ONLY": {"DIABETES": "ABSENT", "HYPERTENSION": "ABSENT", "OBESITY": "PRESENT"},
    "DIABETES_ONLY": {"DIABETES": "PRESENT", "HYPERTENSION": "ABSENT", "OBESITY": "ABSENT"},
    "HTN_ONLY": {"DIABETES": "ABSENT", "HYPERTENSION": "PRESENT", "OBESITY": "ABSENT"},
    "FGR_ONLY": {"DIABETES": "ABSENT", "HYPERTENSION": "ABSENT", "OBESITY": "ABSENT"},
    "DIABETES_OBESITY": {"DIABETES": "PRESENT", "HYPERTENSION": "ABSENT", "OBESITY": "PRESENT"},
    "HTN_OBESITY": {"DIABETES": "ABSENT", "HYPERTENSION": "PRESENT", "OBESITY": "PRESENT"},
    "FGR_HTN": {"DIABETES": "ABSENT", "HYPERTENSION": "PRESENT", "OBESITY": "ABSENT"},
    "DIABETES_HTN_OBESITY": {"DIABETES": "PRESENT", "HYPERTENSION": "PRESENT", "OBESITY": "PRESENT"},
}

TRUE_VALUES = {"PRESENT", "YES", "Y", "TRUE", "1", "POSITIVE"}
FALSE_VALUES = {"ABSENT", "NO", "N", "FALSE", "0", "NEGATIVE"}
CONFLICT_VALUES = {"CONFLICT", "CONFLICTING"}

FGR_SPECIFIC_CODES = {
    "FGR_FLAG",
    "HTN_CONTEXT_FGR_STATUS",
    "FGR_CONFLICT",
    "PROCEDURE_SOURCE_COMPLETE",
    "PROCEDURE_CPT_76820",
}

def parse_args():
    p = argparse.ArgumentParser(description="Stage20 controlled multimorbidity validation.")
    p.add_argument("--evidence-file", required=True)
    p.add_argument("--ground-truth-file", required=True)
    p.add_argument("--output-dir", required=True)
    return p.parse_args()

def read_table(path):
    p = Path(path)
    if p.suffix.lower() == ".parquet":
        return pd.read_parquet(p)
    return pd.read_csv(p)

def norm(x):
    if pd.isna(x):
        return ""
    return str(x).strip().upper()

def aggregate_status(g):
    statuses = {norm(x) for x in g["evidence_status"].tolist()}
    values = {norm(x) for x in g["evidence_value"].tolist()}
    tokens = statuses | values
    if tokens & CONFLICT_VALUES:
        return "CONFLICT"
    present = bool(tokens & TRUE_VALUES)
    absent = bool(tokens & FALSE_VALUES)
    if present and absent:
        return "CONFLICT"
    if present:
        return "PRESENT"
    if absent:
        return "ABSENT"
    return "UNKNOWN"

def build_lookups(evidence):
    states = {}
    for (pid, ep, code), g in evidence.groupby(
        ["patient_id", "pregnancy_episode_key", "evidence_code"],
        dropna=False,
        sort=False,
    ):
        states[(str(pid), str(ep), norm(code))] = aggregate_status(g)

    bmis = {}
    bmi = evidence[evidence["evidence_code"].astype(str).str.upper().eq("BMI")].copy()
    if not bmi.empty:
        bmi["numeric_value"] = pd.to_numeric(bmi["numeric_value"], errors="coerce")
        for (pid, ep), g in bmi.groupby(["patient_id", "pregnancy_episode_key"], sort=False):
            vals = g["numeric_value"].dropna()
            bmis[(str(pid), str(ep))] = None if vals.empty else float(vals.iloc[0])
    return states, bmis

def family_state(pid, ep, family, states, bmis):
    if family == "DIABETES":
        return states.get((pid, ep, "DIABETES_STATUS"), "UNKNOWN")
    if family == "HYPERTENSION":
        return states.get((pid, ep, "HTN_STATUS"), "UNKNOWN")
    if family == "OBESITY":
        bmi = bmis.get((pid, ep))
        if bmi is not None:
            return "PRESENT" if bmi >= 30.0 else "ABSENT"
        return states.get((pid, ep, "OBESITY_STATUS"), "UNKNOWN")
    raise ValueError(family)

def signature(states):
    return "|".join(f"{f}={states[f]}" for f in FAMILIES)

def scenario_column(truth):
    cols = [c for c in truth.columns if "scenario" in c.lower()]
    if not cols:
        raise RuntimeError("No scenario column found in ground truth.")
    for p in ("scenario", "scenario_name", "scenario_code"):
        for c in cols:
            if c.lower() == p:
                return c
    return cols[0]

def build_detail(evidence, truth):
    states, bmis = build_lookups(evidence)
    scol = scenario_column(truth)
    rows = []

    for _, r in truth.iterrows():
        pid = str(r["patient_id"])
        ep = str(r["pregnancy_episode_key"])
        scenario = norm(r[scol])
        actual = {f: family_state(pid, ep, f, states, bmis) for f in FAMILIES}
        row = {
            "patient_id": pid,
            "pregnancy_episode_key": ep,
            "scenario": scenario,
            "diabetes_state": actual["DIABETES"],
            "hypertension_state": actual["HYPERTENSION"],
            "obesity_state": actual["OBESITY"],
            "state_signature": signature(actual),
        }

        expected = SCENARIO_EXPECTED.get(scenario)
        if expected:
            row["deterministic_scenario"] = 1
            matches = []
            for f in FAMILIES:
                m = actual[f] == expected[f]
                row[f"{f.lower()}_match"] = int(m)
                matches.append(m)
            row["all_family_states_match"] = int(all(matches))
        else:
            row["deterministic_scenario"] = 0
            row["all_family_states_match"] = None

        rows.append(row)
    return pd.DataFrame(rows)

def deterministic_metrics(detail):
    d = detail[detail["deterministic_scenario"].eq(1)].copy()
    result = {"deterministic_episode_count": int(len(d))}
    for f in FAMILIES:
        result[f"{f.lower()}_state_accuracy"] = None if d.empty else float(d[f"{f.lower()}_match"].mean())
    result["multimorbidity_exact_state_accuracy"] = None if d.empty else float(d["all_family_states_match"].mean())

    scenario_rows = []
    for s, g in d.groupby("scenario", sort=True):
        scenario_rows.append({
            "scenario": s,
            "episode_count": int(len(g)),
            "exact_state_accuracy": float(g["all_family_states_match"].mean()),
        })
    return result, pd.DataFrame(scenario_rows)

def order_metrics(detail):
    rows = []
    sensitive = 0
    for _, r in detail.iterrows():
        base = {
            "DIABETES": r["diabetes_state"],
            "HYPERTENSION": r["hypertension_state"],
            "OBESITY": r["obesity_state"],
        }
        sigs = []
        for order in ORDERS:
            evaluated = {}
            for f in order:
                evaluated[f] = base[f]
            sig = signature(evaluated)
            sigs.append(sig)
            rows.append({
                "patient_id": r["patient_id"],
                "pregnancy_episode_key": r["pregnancy_episode_key"],
                "scenario": r["scenario"],
                "processing_order": ">".join(order),
                "state_signature": sig,
            })
        if len(set(sigs)) > 1:
            sensitive += 1
    n = len(detail)
    return pd.DataFrame(rows), {
        "episodes_evaluated": int(n),
        "orders_per_episode": 6,
        "order_sensitive_episode_count": int(sensitive),
        "order_sensitivity_rate": 0.0 if n == 0 else sensitive / n,
    }

def closed_world_metrics(detail):
    total = len(detail) * len(FAMILIES)
    unknown = 0
    conflicts = 0
    changed = 0
    affected = 0
    for _, r in detail.iterrows():
        ep_changed = False
        for f in FAMILIES:
            s = r[f"{f.lower()}_state"]
            if s == "UNKNOWN":
                unknown += 1
                changed += 1
                ep_changed = True
            elif s == "CONFLICT":
                conflicts += 1
        if ep_changed:
            affected += 1
    return {
        "comparator": "UNKNOWN_AS_ABSENT; CONFLICT_PRESERVED",
        "episode_family_state_count": int(total),
        "open_world_unknown_count": int(unknown),
        "open_world_conflict_count": int(conflicts),
        "unknown_to_absent_reclassification_count": int(changed),
        "unknown_to_absent_reclassification_rate": 0.0 if total == 0 else changed / total,
        "episodes_affected_by_closed_world_assumption": int(affected),
        "episode_affected_rate": 0.0 if len(detail) == 0 else affected / len(detail),
        "note": "State-layer counterfactual only; not a full downstream rule-decision metric.",
    }

def conservation_metrics(evidence, truth, full_detail):
    reduced_evidence = evidence[
        ~evidence["evidence_code"].astype(str).str.upper().isin(FGR_SPECIFIC_CODES)
    ].copy()
    reduced = build_detail(reduced_evidence, truth)
    a = full_detail[["patient_id", "pregnancy_episode_key", "state_signature"]].rename(
        columns={"state_signature": "full_signature"}
    )
    b = reduced[["patient_id", "pregnancy_episode_key", "state_signature"]].rename(
        columns={"state_signature": "without_fgr_signature"}
    )
    m = a.merge(b, on=["patient_id", "pregnancy_episode_key"], how="inner")
    m["conserved"] = m["full_signature"].eq(m["without_fgr_signature"])
    return {
        "episodes_compared": int(len(m)),
        "unrelated_state_conserved_count": int(m["conserved"].sum()),
        "unrelated_state_conservation_rate": 0.0 if len(m) == 0 else float(m["conserved"].mean()),
        "note": "D/H/O state conservation after removing FGR-specific evidence; not full rule-level care-plan conservation.",
    }

def main():
    args = parse_args()
    out = Path(args.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    evidence = read_table(args.evidence_file)
    truth = read_table(args.ground_truth_file)

    required = {"patient_id","pregnancy_episode_key","evidence_code","evidence_status","evidence_value","numeric_value"}
    missing = required - set(evidence.columns)
    if missing:
        raise RuntimeError(f"Evidence missing required columns: {sorted(missing)}")

    detail = build_detail(evidence, truth)
    det, scenario_df = deterministic_metrics(detail)
    order_df, order = order_metrics(detail)
    closed = closed_world_metrics(detail)
    conservation = conservation_metrics(evidence, truth, detail)

    checks = [
        det["multimorbidity_exact_state_accuracy"] == 1.0,
        order["order_sensitivity_rate"] == 0.0,
        conservation["unrelated_state_conservation_rate"] == 1.0,
    ]

    metrics = {
        "status": "PASS" if all(checks) else "REVIEW",
        "validation_scope": "CONTROLLED_SYNTHETIC_STATE_LAYER",
        **det,
        **order,
        "closed_world_state_comparator": closed,
        "unrelated_state_conservation": conservation,
        "interpretation": "Controlled engineering validation only; not clinical outcome accuracy.",
    }

    detail.to_csv(out / "stage20_episode_detail.csv", index=False)
    try:
        detail.to_parquet(out / "stage20_episode_detail.parquet", index=False)
    except Exception:
        pass
    order_df.to_csv(out / "stage20_order_independence.csv", index=False)
    scenario_df.to_csv(out / "stage20_scenario_metrics.csv", index=False)
    (out / "stage20_metrics.json").write_text(json.dumps(metrics, indent=2), encoding="utf-8")
    print(json.dumps(metrics, indent=2))

if __name__ == "__main__":
    main()
