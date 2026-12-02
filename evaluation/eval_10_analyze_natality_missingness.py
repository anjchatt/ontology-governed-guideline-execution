#!/usr/bin/env python3
"""
Stage 21B - Population-scale closed-world comparison on CDC Natality 2024.

File-only. Reads the governed state file already produced in the Graph1
notebook (cdc_2024_state_validation.parquet). No SQL, no patient data
(public-use file; record keys are generated locally).

Question
--------
If missing reporting were treated as ABSENT (closed world), how many birth
records would be silently assigned a lower-morbidity diabetes / hypertension /
obesity profile than the evidence supports?

Outputs
-------
  21B_cdc_unknown_by_condition.csv      UNKNOWN count per condition
  21B_cdc_group_open_vs_closed.csv      8 multimorbidity groups, open vs closed world
  21B_cdc_misassignment_matrix.csv      open-world pattern -> closed-world group
  21B_cdc_closed_world_summary.json
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

COLS = ["diabetes_status", "hypertension_status", "obesity_status"]
LABEL = {"diabetes_status": "DIABETES", "hypertension_status": "HTN", "obesity_status": "OBESITY"}


def group(d, h, o):
    if d and h and o:
        return "DIABETES_HTN_OBESITY"
    if d and h:
        return "DIABETES_HTN"
    if d and o:
        return "DIABETES_OBESITY"
    if h and o:
        return "HTN_OBESITY"
    if d:
        return "DIABETES_ONLY"
    if h:
        return "HTN_ONLY"
    if o:
        return "OBESITY_ONLY"
    return "NONE"


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--cdc-parquet", required=True,
                   help="Path to the governed-state Parquet created from the CDC/NCHS public-use file")
    p.add_argument("--output-dir", default="stage21B_output")
    a = p.parse_args()

    df = pd.read_parquet(a.cdc_parquet, columns=COLS)
    n = len(df)
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    by_cond = []
    for c in COLS:
        vc = df[c].value_counts(dropna=False).to_dict()
        by_cond.append({"condition": LABEL[c], "present": int(vc.get("PRESENT", 0)), "absent": int(vc.get("ABSENT", 0)),
                        "unknown": int(vc.get("UNKNOWN", 0)), "unknown_rate": vc.get("UNKNOWN", 0) / n})
    pd.DataFrame(by_cond).to_csv(out / "21B_cdc_unknown_by_condition.csv", index=False)

    unknown_any = df[COLS].eq("UNKNOWN").any(axis=1)
    # Aggregate on the (small) set of distinct state patterns to keep memory low.
    pat = df.groupby(COLS, dropna=False).size().reset_index(name="records")
    pat["closed_world_group"] = [
        group(d == "PRESENT", h == "PRESENT", o == "PRESENT")
        for d, h, o in zip(pat[COLS[0]], pat[COLS[1]], pat[COLS[2]])
    ]
    pat["has_unknown"] = pat[COLS].eq("UNKNOWN").any(axis=1)
    pat["open_world_group"] = [
        g if not u else "INDETERMINATE" for g, u in zip(pat["closed_world_group"], pat["has_unknown"])
    ]
    pat["pattern"] = pat[COLS].astype(str).agg("|".join, axis=1)
    pat.sort_values("records", ascending=False)[
        ["pattern", "records", "open_world_group", "closed_world_group"]
    ].to_csv(out / "21B_cdc_misassignment_matrix.csv", index=False)

    groups = ["NONE", "OBESITY_ONLY", "HTN_ONLY", "HTN_OBESITY", "DIABETES_ONLY",
              "DIABETES_OBESITY", "DIABETES_HTN_OBESITY", "DIABETES_HTN"]
    cmp_rows = []
    for g in groups:
        open_n = int(pat.loc[pat["open_world_group"] == g, "records"].sum())
        closed_n = int(pat.loc[pat["closed_world_group"] == g, "records"].sum())
        absorbed = int(pat.loc[(pat["closed_world_group"] == g) & pat["has_unknown"], "records"].sum())
        cmp_rows.append({"multimorbidity_group": g, "open_world_known_records": open_n,
                         "closed_world_records": closed_n, "records_absorbed_from_unknown": absorbed,
                         "closed_world_inflation_pct": (absorbed / open_n * 100) if open_n else None})
    pd.DataFrame(cmp_rows).to_csv(out / "21B_cdc_group_open_vs_closed.csv", index=False)

    unk = int(unknown_any.sum())
    to_none = int(pat.loc[pat["has_unknown"] & (pat["closed_world_group"] == "NONE"), "records"].sum())
    summary = {
        "status": "PASS",
        "source": "CDC NCHS Natality 2024 public-use file, governed state mapping (Graph1 notebook)",
        "records": n,
        "records_with_any_unknown": unk,
        "records_with_any_unknown_rate": unk / n,
        "unknown_by_condition": by_cond,
        "closed_world_records_reassigned_to_NONE": to_none,
        "comparator": "UNKNOWN_AS_ABSENT",
        "interpretation": ("Under the closed-world assumption every record with an unreported condition is "
                           "assigned a condition profile as if the condition were absent. Under the governed "
                           "open-world rule these records remain indeterminate and are excluded from "
                           "condition-group statistics and from execution."),
        "limits": ("CDC reports gestational age at birth, not at a prenatal decision point, and does not carry "
                   "medication state; this is a state-layer comparison, not a care-plan comparison."),
    }
    (out / "21B_cdc_closed_world_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("Stage 21B CDC closed-world comparison")
    print(f"Records: {n:,}")
    print(f"Records with >=1 unreported condition: {unk:,} ({unk / n:.2%})")
    for r in by_cond:
        print(f"  {r['condition']:<8} UNKNOWN={r['unknown']:,} ({r['unknown_rate']:.2%})")
    print(f"Closed world would place {to_none:,} of them in the NONE group.")
    print(f"Outputs in {out.resolve()}")


if __name__ == "__main__":
    main()
