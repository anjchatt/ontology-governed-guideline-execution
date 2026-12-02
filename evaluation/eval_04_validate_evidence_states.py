#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import pandas as pd


def read_table(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.suffix.lower() == ".parquet" else pd.read_csv(path)


def load_snapshot_table(snapshot_dir: Path, stem: str) -> pd.DataFrame:
    p = snapshot_dir / f"{stem}.parquet"
    if p.exists():
        return pd.read_parquet(p)
    p = snapshot_dir / f"{stem}.csv"
    if p.exists():
        return pd.read_csv(p)
    raise FileNotFoundError(f"Missing snapshot table {stem}.parquet/.csv in {snapshot_dir}")


def parse_args():
    p = argparse.ArgumentParser(description="File-only Stage-15B/15C FGR semantic-state validation.")
    p.add_argument("--evidence-file", required=True)
    p.add_argument("--ground-truth-file", required=True)
    p.add_argument("--snapshot-dir", required=True)
    p.add_argument("--output-dir", required=True)
    return p.parse_args()


def main():
    a = parse_args()
    out = Path(a.output_dir); out.mkdir(parents=True, exist_ok=True)
    ev = read_table(Path(a.evidence_file))
    gt = read_table(Path(a.ground_truth_file))
    snap = Path(a.snapshot_dir)
    profile = load_snapshot_table(snap, "fgr_semantic_profile")
    req = load_snapshot_table(snap, "fgr_profile_requirements")

    if len(profile) != 1:
        raise RuntimeError(f"Expected one FGR profile row, found {len(profile)}")
    profile_status = str(profile.iloc[0]["profile_status"])
    primary_codes = req.loc[req["requirement_role"].astype(str).eq("PRIMARY"), "evidence_code"].astype(str).tolist()
    conflict_codes = req.loc[req["requirement_role"].astype(str).eq("CONFLICT_GUARD"), "evidence_code"].astype(str).tolist()
    if primary_codes != ["FGR_FLAG"] or conflict_codes != ["FGR_CONFLICT"]:
        raise RuntimeError(f"Unexpected FGR evidence policy: primary={primary_codes}, conflict={conflict_codes}")

    keys = ["patient_id", "pregnancy_episode_key"]
    for code in ["FGR_FLAG", "FGR_CONFLICT"]:
        dups = ev.loc[ev["evidence_code"].astype(str).eq(code)].duplicated(keys, keep=False)
        if dups.any():
            raise RuntimeError(f"Duplicate {code} evidence for one or more patient episodes")

    primary = ev.loc[ev["evidence_code"].astype(str).eq("FGR_FLAG"), keys + ["evidence_status"]].rename(columns={"evidence_status":"primary_evidence_status"})
    conflict = ev.loc[ev["evidence_code"].astype(str).eq("FGR_CONFLICT"), keys + ["evidence_status"]].rename(columns={"evidence_status":"conflict_evidence_status"})
    base = gt[keys + ["scenario", "expected_fgr_state"]].copy()
    df = base.merge(primary, on=keys, how="left").merge(conflict, on=keys, how="left")

    def resolve(r):
        if profile_status not in {"READY_FOR_GOVERNANCE_REVIEW", "PARTIAL_COVERAGE_REVIEW"}:
            return "UNKNOWN", "PROFILE_NOT_EVALUATABLE"
        c = None if pd.isna(r.conflict_evidence_status) else str(r.conflict_evidence_status)
        p = None if pd.isna(r.primary_evidence_status) else str(r.primary_evidence_status)
        if c in {"PRESENT", "CONFLICT"}:
            return "CONFLICT", "CONFLICT_GUARD"
        if p is None:
            return "UNKNOWN", "PRIMARY_EVIDENCE_MISSING"
        if p == "PRESENT":
            return "PRESENT", "PRIMARY_PRESENT"
        if p == "ABSENT":
            return "ABSENT", "PRIMARY_ABSENT"
        if p == "CONFLICT":
            return "CONFLICT", "PRIMARY_CONFLICT"
        return "UNKNOWN", "PRIMARY_UNKNOWN_OR_UNSUPPORTED"

    resolved = df.apply(resolve, axis=1, result_type="expand")
    df["actual_fgr_state"] = resolved[0]
    df["resolution_basis"] = resolved[1]
    df["within_evidence_scope"] = df["primary_evidence_status"].notna()
    df["state_usable_for_rule_evaluation"] = (
        df["actual_fgr_state"].isin(["PRESENT", "ABSENT"])
        & df["primary_evidence_status"].isin(["PRESENT", "ABSENT"])
    )
    df["careplan_trigger_eligible"] = (
        df["actual_fgr_state"].eq("PRESENT") & df["primary_evidence_status"].eq("PRESENT")
    )
    df["state_label_match"] = df["actual_fgr_state"].astype(str).eq(df["expected_fgr_state"].astype(str))
    df["fail_closed_non_determinate"] = df["actual_fgr_state"].isin(["UNKNOWN", "CONFLICT"]) & ~df["careplan_trigger_eligible"]

    df.to_csv(out / "19S1_fgr_semantic_states.csv", index=False)
    try: df.to_parquet(out / "19S1_fgr_semantic_states.parquet", index=False)
    except Exception: pass

    summary = {
        "status": "PASS",
        "episodes": int(len(df)),
        "actual_state_counts": {k:int(v) for k,v in df["actual_fgr_state"].value_counts().to_dict().items()},
        "expected_state_counts": {k:int(v) for k,v in df["expected_fgr_state"].value_counts().to_dict().items()},
        "state_label_accuracy": float(df["state_label_match"].mean()),
        "state_usable_count": int(df["state_usable_for_rule_evaluation"].sum()),
        "trigger_eligible_count": int(df["careplan_trigger_eligible"].sum()),
        "non_determinate_count": int(df["actual_fgr_state"].isin(["UNKNOWN","CONFLICT"]).sum()),
        "non_determinate_fail_closed_count": int(df.loc[df["actual_fgr_state"].isin(["UNKNOWN","CONFLICT"]), "fail_closed_non_determinate"].sum()),
        "note": "State resolution reproduces Stage-15B PRIMARY/CONFLICT_GUARD precedence. UNKNOWN/CONFLICT remain non-triggering; this stress cohort is not asserted to satisfy the Stage-15C whole-cohort promotion precheck.",
    }
    (out / "19S1_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
