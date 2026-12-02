#!/usr/bin/env python3
import argparse, json
from pathlib import Path
import pandas as pd

p=argparse.ArgumentParser()
p.add_argument("--dir",default="synthea_validation_ready")
a=p.parse_args()
d=Path(a.dir)

ep=pd.read_csv(d/"synthea_validation_episodes.csv")
ev=pd.read_csv(d/"synthea_validation_evidence.csv")
gt=pd.read_csv(d/"synthea_validation_ground_truth.csv")

errors=[]
if len(ep)!=len(gt): errors.append("episode/truth count mismatch")
if gt["patient_id"].duplicated().any(): errors.append("duplicate patient_id in ground truth")

required={
"GESTATIONAL_AGE","BMI","OBESITY_STATUS","DIABETES_STATUS","DIABETES_TYPE",
"HTN_STATUS","HTN_CATEGORY","HTN_MEDICATION_STATE","FGR_FLAG",
"HTN_CONTEXT_FGR_STATUS","FGR_CONFLICT","PROCEDURE_SOURCE_COMPLETE"
}
missing=sorted(required-set(ev["evidence_code"].astype(str)))
if missing: errors.append(f"missing evidence codes: {missing}")
if "PROCEDURE_CPT_76820" not in set(ev["evidence_code"].astype(str)):
    errors.append("no CPT 76820 synthetic procedure events found")

report={
"status":"FAIL" if errors else "PASS",
"episode_count":len(ep),
"evidence_row_count":len(ev),
"truth_row_count":len(gt),
"scenario_counts":gt["scenario"].value_counts().sort_index().to_dict(),
"errors":errors
}
print(json.dumps(report,indent=2))
if errors: raise SystemExit(1)
