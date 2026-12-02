#!/usr/bin/env python3
from __future__ import annotations
import argparse,json
from pathlib import Path
import pandas as pd

def read_any(base:Path,stem:str):
    p=base/f"{stem}.parquet"
    if p.exists(): return pd.read_parquet(p)
    p=base/f"{stem}.csv"
    if p.exists(): return pd.read_csv(p)
    raise FileNotFoundError(stem)
def parse_args():
    p=argparse.ArgumentParser(); p.add_argument("--results-dir",required=True); p.add_argument("--output-dir",required=True); return p.parse_args()
def safe_div(a,b): return None if b==0 else float(a/b)
def main():
    a=parse_args(); rdir=Path(a.results_dir); out=Path(a.output_dir); out.mkdir(parents=True,exist_ok=True)
    s1=read_any(rdir,"19S1_fgr_semantic_states"); s2=read_any(rdir,"19S2_fgr_applicability"); s3=read_any(rdir,"19S3_fgr_completion")
    nondet=s1["actual_fgr_state"].isin(["UNKNOWN","CONFLICT"])
    state_acc=float(s1["state_label_match"].mean())
    fail_closed=safe_div(int((nondet & ~s1["careplan_trigger_eligible"].astype(bool)).sum()),int(nondet.sum()))
    exp_active=s2["expected_execution_allowed"].astype(int).eq(1); act_active=s2["execution_allowed"].astype(int).eq(1)
    tp=int((exp_active & act_active).sum()); fp=int((~exp_active & act_active).sum()); fn=int((exp_active & ~act_active).sum())
    precision=safe_div(tp,tp+fp); recall=safe_div(tp,tp+fn); f1=None if precision is None or recall is None or precision+recall==0 else 2*precision*recall/(precision+recall)
    completion_acc=float(s3["completion_label_match"].mean()) if len(s3) else None
    overclaim=int(((s3["completion_status"]=="SATISFIED") & (s3["expected_completion_status"]!="SATISFIED")).sum()) if len(s3) else 0
    unknown_exp=s3["expected_completion_status"].eq("UNKNOWN_NO_GOVERNED_EVENT_SOURCE") if len(s3) else pd.Series([],dtype=bool)
    unknown_pres=safe_div(int((unknown_exp & s3["completion_status"].eq("UNKNOWN_NO_GOVERNED_EVENT_SOURCE")).sum()),int(unknown_exp.sum())) if len(s3) else None
    metrics={
      "status":"PASS",
      "fgr_state_accuracy":state_acc,
      "non_determinate_fail_closed_rate":fail_closed,
      "applicability_raw_gt_exact_label_accuracy":float(s2["exact_label_match"].mean()),
      "applicability_engine_aligned_label_accuracy":float(s2["engine_aligned_label_match"].mean()),
      "applicability_execution_decision_accuracy":float(s2["execution_decision_match"].mean()),
      "applicability_precision_active":precision,"applicability_recall_active":recall,"applicability_f1_active":f1,
      "expected_active_count":int(exp_active.sum()),"actual_active_count":int(act_active.sum()),"tp":tp,"fp":fp,"fn":fn,
      "conditional_completion_accuracy":completion_acc,"completion_overclaim_count":overclaim,
      "unknown_source_preservation_rate":unknown_pres,
      "completion_evaluated_count":int(len(s3)),
      "completion_evaluation_coverage_of_expected_active":safe_div(int(len(s3)), int(exp_active.sum())),
      "interpretation":"These are controlled-engine validation metrics against prespecified synthetic ground truth. They are not clinical outcome metrics."
    }
    (out/"stage19_fgr_metrics.json").write_text(json.dumps(metrics,indent=2),encoding="utf-8")
    pd.DataFrame([{"metric":k,"value":v} for k,v in metrics.items() if k not in {"interpretation","status"}]).to_csv(out/"stage19_fgr_metrics.csv",index=False)
    pd.crosstab(s1["expected_fgr_state"],s1["actual_fgr_state"],dropna=False).to_csv(out/"fgr_state_confusion.csv")
    pd.crosstab(s2["expected_fgr_rule_status"],s2["applicability_status"],dropna=False).to_csv(out/"fgr_applicability_confusion.csv")
    if len(s3): pd.crosstab(s3["expected_completion_status"],s3["completion_status"],dropna=False).to_csv(out/"fgr_completion_confusion.csv")
    print(json.dumps(metrics,indent=2))
if __name__=="__main__": main()
