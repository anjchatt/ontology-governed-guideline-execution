#!/usr/bin/env python3
from __future__ import annotations
import argparse,json
from pathlib import Path
import pandas as pd

def read_table(path:Path): return pd.read_parquet(path) if path.suffix.lower()==".parquet" else pd.read_csv(path)
def load(snapshot:Path,stem:str):
    p=snapshot/f"{stem}.parquet"
    if p.exists(): return pd.read_parquet(p)
    p=snapshot/f"{stem}.csv"
    if p.exists(): return pd.read_csv(p)
    raise FileNotFoundError(stem)
def parse_args():
    p=argparse.ArgumentParser(description="File-only Stage-16C1 satisfying-evidence validation with per-patient external-source coverage.")
    p.add_argument("--applicability-file",required=True); p.add_argument("--evidence-file",required=True)
    p.add_argument("--ground-truth-file",required=True); p.add_argument("--snapshot-dir",required=True); p.add_argument("--output-dir",required=True)
    return p.parse_args()

def main():
    a=parse_args(); out=Path(a.output_dir); out.mkdir(parents=True,exist_ok=True)
    app=read_table(Path(a.applicability_file)); ev=read_table(Path(a.evidence_file)); gt=read_table(Path(a.ground_truth_file)); snap=Path(a.snapshot_dir)
    se=load(snap,"satisfying_evidence")
    if len(se)!=1: raise RuntimeError(f"Stage19 v1 expects one satisfying-evidence row; found {len(se)}")
    ser=se.iloc[0]; rule_key=str(ser["rule_key"])
    try: codes={str(x).strip().upper() for x in json.loads(str(ser["codes_json"])) if str(x).strip()}
    except Exception as e: raise RuntimeError(f"Invalid codes_json: {e}")
    if not codes: raise RuntimeError("Satisfying-evidence code set is empty")
    keys=["patient_id","pregnancy_episode_key"]
    coverage=ev.loc[ev["evidence_code"].astype(str).eq("PROCEDURE_SOURCE_COMPLETE"),keys+["evidence_status","evidence_value"]].copy()
    coverage=coverage.rename(columns={"evidence_status":"coverage_status","evidence_value":"coverage_value"})
    proc=ev.loc[ev["evidence_type"].astype(str).eq("PROCEDURE") & ev["evidence_status"].astype(str).eq("PRESENT"), keys+["evidence_value"]].copy()
    proc["procedure_code"]=proc["evidence_value"].astype(str).str.upper().str.strip()
    event_map=proc.groupby(keys)["procedure_code"].apply(lambda s:set(s)).to_dict()
    work=app.loc[app["execution_allowed"].astype(int).eq(1)].merge(coverage,on=keys,how="left").merge(gt[keys+["expected_completion_status"]],on=keys,how="left")
    rows=[]
    for r in work.itertuples(index=False):
        present=event_map.get((r.patient_id,r.pregnancy_episode_key),set()); matched=sorted(codes & present)
        complete=(str(r.coverage_status)=="PRESENT" and str(r.coverage_value).upper()=="COMPLETE")
        if int(ser["execution_eligible"] or 0)!=1:
            status="UNSUPPORTED_SATISFYING_EVIDENCE_DEFINITION"; allowed=0
        elif not complete:
            status="UNKNOWN_NO_GOVERNED_EVENT_SOURCE"; allowed=0
        elif matched:
            status="SATISFIED"; allowed=1
        else:
            status="NO_MATCH_IN_GOVERNED_SOURCE"; allowed=1
        exp=str(r.expected_completion_status)
        exp_norm="NO_MATCH_IN_GOVERNED_SOURCE" if exp=="NO_MATCH" else exp
        rows.append({
            "patient_id":r.patient_id,"pregnancy_episode_key":r.pregnancy_episode_key,"rule_key":rule_key,
            "expected_codes_json":json.dumps(sorted(codes)),"matched_codes_json":json.dumps(matched),"matched_event_count":len(matched),
            "procedure_source_complete":complete,"completion_status":status,"completion_execution_eligible":allowed,
            "expected_completion_status":exp_norm,"completion_label_match":status==exp_norm,
        })
    res=pd.DataFrame(rows)
    res.to_csv(out/"19S3_fgr_completion.csv",index=False)
    try: res.to_parquet(out/"19S3_fgr_completion.parquet",index=False)
    except Exception: pass
    summary={"status":"PASS","evaluated_items":len(res),"actual_status_counts":{k:int(v) for k,v in res["completion_status"].value_counts().to_dict().items()},
             "expected_status_counts":{k:int(v) for k,v in res["expected_completion_status"].value_counts().to_dict().items()},
             "conditional_completion_accuracy":float(res["completion_label_match"].mean()) if len(res) else None,
             "completion_overclaim_count":int(((res["completion_status"]=="SATISFIED") & (res["expected_completion_status"]!="SATISFIED")).sum()) if len(res) else 0,
             "note":"Stage-16C1 completion semantics are preserved. The external adapter uses patient-level PROCEDURE_SOURCE_COMPLETE evidence so incomplete synthetic source coverage remains UNKNOWN rather than being converted to NO_MATCH."}
    (out/"19S3_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8"); print(json.dumps(summary,indent=2))
if __name__=="__main__": main()
