#!/usr/bin/env python3
from __future__ import annotations
import argparse, hashlib, json
from pathlib import Path
from datetime import date, timedelta
import pandas as pd

def parse_args():
    p=argparse.ArgumentParser()
    p.add_argument("--synthea-csv-dir", required=True)
    p.add_argument("--overlay", required=True)
    p.add_argument("--output-dir", default="synthea_validation_ready")
    p.add_argument("--validation-run-id", default="VAL_SYN_2026_001")
    p.add_argument("--reference-date", default="2026-09-19")
    return p.parse_args()

def find_col(df,*names):
    m={str(c).lower():c for c in df.columns}
    for n in names:
        if n.lower() in m:
            return m[n.lower()]
    return None

def episode_key(pid,rownum):
    h=hashlib.sha256(f"{pid}|{rownum}".encode()).digest()
    return int.from_bytes(h[:8],"big") & 0x7FFFFFFFFFFFFFFF

def add(rows,run_id,scenario,pid,ep,code,etype,status,value=None,numeric=None,edate=None,source_col="",method="CONTROLLED_OVERLAY",eligible=True):
    rows.append({
        "validation_run_id":run_id,
        "source_dataset":"SYNTHEA_CONTROLLED_VALIDATION",
        "scenario":scenario,
        "patient_id":pid,
        "pregnancy_episode_key":ep,
        "evidence_code":code,
        "evidence_type":etype,
        "evidence_status":status,
        "evidence_value":None if value is None else str(value),
        "numeric_value":numeric,
        "evidence_date":edate,
        "source_object":"controlled_synthea_overlay",
        "source_column":source_col,
        "source_method":method,
        "execution_eligible":bool(eligible),
    })

def main():
    a=parse_args()
    src=Path(a.synthea_csv_dir)
    out=Path(a.output_dir)
    out.mkdir(parents=True,exist_ok=True)

    patients_path=src/"patients.csv"
    if not patients_path.exists():
        raise FileNotFoundError(f"Missing {patients_path}")

    patients=pd.read_csv(patients_path,dtype=str)
    overlay=pd.read_csv(a.overlay)

    # Preflight must reject incompatible cohorts, not silently recast them as Synthea.
    patient_fields = {str(c).strip().lower() for c in patients.columns}
    overlay_fields = {str(c).strip().lower() for c in overlay.columns}
    if {"subject_id", "anchor_age", "anchor_year"}.issubset(patient_fields):
        raise RuntimeError(
            "This patients.csv has MIMIC-IV style fields "
            "(subject_id, anchor_age, anchor_year), not Synthea patient fields. "
            "Do not rename MIMIC columns or use this file as synthetic Synthea data. "
            "Generate a new Synthea CSV export (Id, BIRTHDATE, GENDER) "
            "and point --synthea-csv-dir to its CSV directory."
        )
    required_patient_fields = {"id", "birthdate", "gender"}
    if not required_patient_fields.issubset(patient_fields):
        missing = sorted(required_patient_fields - patient_fields)
        raise RuntimeError(
            f"Invalid Synthea patients.csv. Missing required columns: {missing}. "
            f"Found: {list(patients.columns)}. This pipeline requires a genuine "
            "Synthea CSV export and must not accept renamed data from other sources."
        )
    if overlay.empty:
        raise RuntimeError(
            f"Scenario file has 0 data rows: {a.overlay}. "
            "The template is header-only. Prepare and review controlled synthetic "
            "scenarios, including expected states, applicability and completion "
            "labels, before running evaluation."
        )
    required_overlay_fields = {
        "scenario", "gestational_age_weeks", "bmi", "obesity_state_expected",
        "diabetes_state_expected", "diabetes_type_expected", "htn_state_expected",
        "htn_type_expected", "htn_medication_state_expected",
        "fgr_primary_evidence_status", "fgr_conflict_guard_status",
        "fgr_state_expected", "expected_fgr_rule_status",
        "procedure_history_complete", "doppler_76820_performed",
        "doppler_week", "expected_completion_status",
    }
    if not required_overlay_fields.issubset(overlay_fields):
        missing = sorted(required_overlay_fields - overlay_fields)
        raise RuntimeError(f"Scenario overlay missing required columns: {missing}")
    for name in ["scenario", "gestational_age_weeks", "fgr_primary_evidence_status",
                 "fgr_conflict_guard_status", "fgr_state_expected",
                 "expected_fgr_rule_status", "procedure_history_complete",
                 "doppler_76820_performed", "expected_completion_status"]:
        if overlay[name].isna().any() or overlay[name].astype(str).str.strip().eq("").any():
            raise RuntimeError(f"Scenario overlay contains blank required values in column {name}.")
    for name in ["procedure_history_complete", "doppler_76820_performed"]:
        if not overlay[name].astype(str).str.strip().isin({"0", "1"}).all():
            raise RuntimeError(f"Scenario overlay column {name} must contain only 0 or 1.")
    has_procedure = overlay["doppler_76820_performed"].astype(str).str.strip().eq("1")
    if has_procedure.any() and overlay.loc[has_procedure, "doppler_week"].isna().any():
        raise RuntimeError("doppler_week is required when doppler_76820_performed is 1.")

    id_col=find_col(patients,"Id","ID","PATIENT","patient_id")
    if not id_col:
        raise RuntimeError(f"No patient ID column found. Columns={list(patients.columns)}")

    gender_col=find_col(patients,"GENDER","gender")
    cohort=patients.copy()
    if gender_col:
        cohort=cohort[cohort[gender_col].astype(str).str.upper().eq("F")]
    cohort=cohort.drop_duplicates(subset=[id_col]).reset_index(drop=True)

    if len(cohort)<len(overlay):
        raise RuntimeError(
            f"Need {len(overlay):,} Synthea patients but found {len(cohort):,}. "
            f"Re-run Synthea with a larger population or reduce overlay size."
        )

    cohort=cohort.iloc[:len(overlay)].reset_index(drop=True)
    ref=date.fromisoformat(a.reference_date)

    episodes=[]; evidence=[]; truth=[]

    for i in range(len(overlay)):
        o=overlay.iloc[i]
        pid=str(cohort.iloc[i][id_col])
        scenario=str(o["scenario"])
        ga=float(o["gestational_age_weeks"])
        ep=episode_key(pid,i+1)
        preg_start=ref-timedelta(days=round(ga*7))

        episodes.append({
            "validation_run_id":a.validation_run_id,
            "source_dataset":"SYNTHEA_CONTROLLED_VALIDATION",
            "scenario":scenario,
            "patient_id":pid,
            "pregnancy_episode_key":ep,
            "pregnancy_start_date":preg_start.isoformat(),
            "reference_date":ref.isoformat(),
            "current_gestational_age":ga,
        })

        add(evidence,a.validation_run_id,scenario,pid,ep,"GESTATIONAL_AGE","MEASUREMENT","PRESENT",ga,ga,ref.isoformat(),"gestational_age_weeks")

        if pd.isna(o["bmi"]):
            add(evidence,a.validation_run_id,scenario,pid,ep,"BMI","MEASUREMENT","UNKNOWN",source_col="bmi")
        else:
            bmi=float(o["bmi"])
            add(evidence,a.validation_run_id,scenario,pid,ep,"BMI","MEASUREMENT","PRESENT",bmi,bmi,ref.isoformat(),"bmi")

        obesity=str(o["obesity_state_expected"])
        diabetes=str(o["diabetes_state_expected"])
        dtype=str(o["diabetes_type_expected"])
        htn=str(o["htn_state_expected"])
        htype=str(o["htn_type_expected"])
        hmed=str(o["htn_medication_state_expected"])
        fgr_primary=str(o["fgr_primary_evidence_status"])
        fgr_conflict=str(o["fgr_conflict_guard_status"])

        add(evidence,a.validation_run_id,scenario,pid,ep,"OBESITY_STATUS","CONDITION",obesity,obesity,source_col="obesity_state_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"DIABETES_STATUS","CONDITION",diabetes,diabetes,source_col="diabetes_state_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"DIABETES_TYPE","CONTEXT","UNKNOWN" if dtype=="UNKNOWN" else ("ABSENT" if dtype=="NONE" else "PRESENT"),dtype,source_col="diabetes_type_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"HTN_STATUS","CONDITION",htn,htn,source_col="htn_state_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"HTN_CATEGORY","CONTEXT","UNKNOWN" if htype=="UNKNOWN" else ("ABSENT" if htype=="NONE" else "PRESENT"),htype,source_col="htn_type_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"HTN_MEDICATION_STATE","CONTEXT","UNKNOWN" if hmed=="UNKNOWN" else ("ABSENT" if hmed=="NOT_APPLICABLE" else "PRESENT"),hmed,source_col="htn_medication_state_expected")

        add(evidence,a.validation_run_id,scenario,pid,ep,"FGR_FLAG","CONDITION",fgr_primary,fgr_primary,source_col="fgr_primary_evidence_status")
        add(evidence,a.validation_run_id,scenario,pid,ep,"HTN_CONTEXT_FGR_STATUS","CORROBORATING",htn,htn,source_col="htn_state_expected")
        add(evidence,a.validation_run_id,scenario,pid,ep,"FGR_CONFLICT","QUALITY_GUARD",fgr_conflict,fgr_conflict,source_col="fgr_conflict_guard_status")

        proc_complete=bool(int(o["procedure_history_complete"]))
        add(evidence,a.validation_run_id,scenario,pid,ep,"PROCEDURE_SOURCE_COMPLETE","SOURCE_COVERAGE","PRESENT" if proc_complete else "UNKNOWN","COMPLETE" if proc_complete else "INCOMPLETE",source_col="procedure_history_complete")

        if int(o["doppler_76820_performed"])==1:
            dw=float(o["doppler_week"])
            edate=(preg_start+timedelta(days=round(dw*7))).isoformat()
            add(evidence,a.validation_run_id,scenario,pid,ep,"PROCEDURE_CPT_76820","PROCEDURE","PRESENT","76820",edate=edate,source_col="doppler_76820_performed",method="CONTROLLED_OVERLAY_PROCEDURE_EVENT")

        truth.append({
            "validation_run_id":a.validation_run_id,
            "source_dataset":"SYNTHEA_CONTROLLED_VALIDATION",
            "scenario":scenario,
            "patient_id":pid,
            "pregnancy_episode_key":ep,
            "current_gestational_age":ga,
            "expected_obesity_state":obesity,
            "expected_diabetes_state":diabetes,
            "expected_diabetes_type":dtype,
            "expected_htn_state":htn,
            "expected_htn_type":htype,
            "expected_fgr_state":str(o["fgr_state_expected"]),
            "expected_fgr_rule_status":str(o["expected_fgr_rule_status"]),
            "expected_completion_status":str(o["expected_completion_status"]),
        })

    ep_df=pd.DataFrame(episodes)
    ev_df=pd.DataFrame(evidence)
    gt_df=pd.DataFrame(truth)

    ep_df.to_csv(out/"synthea_validation_episodes.csv",index=False)
    ev_df.to_csv(out/"synthea_validation_evidence.csv",index=False)
    gt_df.to_csv(out/"synthea_validation_ground_truth.csv",index=False)

    parquet="WRITTEN"
    try:
        ep_df.to_parquet(out/"synthea_validation_episodes.parquet",index=False)
        ev_df.to_parquet(out/"synthea_validation_evidence.parquet",index=False)
        gt_df.to_parquet(out/"synthea_validation_ground_truth.parquet",index=False)
    except Exception as e:
        parquet=f"SKIPPED: {type(e).__name__}: {e}"

    summary={
        "status":"PASS",
        "validation_run_id":a.validation_run_id,
        "episodes_created":len(ep_df),
        "evidence_rows_created":len(ev_df),
        "ground_truth_rows_created":len(gt_df),
        "parquet_status":parquet,
        "scenario_counts":gt_df["scenario"].value_counts().sort_index().to_dict(),
        "fgr_state_counts":gt_df["expected_fgr_state"].value_counts().to_dict(),
        "fgr_rule_status_counts":gt_df["expected_fgr_rule_status"].value_counts().to_dict(),
        "completion_status_counts":gt_df["expected_completion_status"].value_counts().to_dict(),
        "note":"Controlled overlay is experimental truth layered on Synthea synthetic patients; it is not an assertion that raw Synthea emitted these condition labels."
    }
    (out/"synthea_validation_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")

    print("PASS: Synthea validation files created.")
    print(f"Episodes:      {len(ep_df):,}")
    print(f"Evidence rows: {len(ev_df):,}")
    print(f"Ground truth:  {len(gt_df):,}")
    print(f"Parquet:       {parquet}")

if __name__=="__main__":
    main()
