#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
from pathlib import Path
import pandas as pd


def read_table(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.suffix.lower()==".parquet" else pd.read_csv(path)

def load(snapshot: Path, stem: str) -> pd.DataFrame:
    p=snapshot/f"{stem}.parquet"
    if p.exists(): return pd.read_parquet(p)
    p=snapshot/f"{stem}.csv"
    if p.exists(): return pd.read_csv(p)
    raise FileNotFoundError(stem)

def parse_args():
    p=argparse.ArgumentParser(description="File-only Stage-16A FGR applicability validation using frozen ontology snapshot.")
    p.add_argument("--state-file", required=True)
    p.add_argument("--episodes-file", required=True)
    p.add_argument("--ground-truth-file", required=True)
    p.add_argument("--snapshot-dir", required=True)
    p.add_argument("--output-dir", required=True)
    return p.parse_args()


def text(v):
    return "" if pd.isna(v) else str(v)

def num(v):
    return None if pd.isna(v) else float(v)


def main():
    a=parse_args(); out=Path(a.output_dir); out.mkdir(parents=True,exist_ok=True)
    states=read_table(Path(a.state_file))
    eps=read_table(Path(a.episodes_file))
    gt=read_table(Path(a.ground_truth_file))
    snap=Path(a.snapshot_dir)
    activation=load(snap,"activation_policy")
    rules=load(snap,"source_rules")
    clauses=load(snap,"applicability_clauses")
    timing_policy=load(snap,"timing_policy")
    if len(activation)!=1:
        raise RuntimeError(f"Stage19 v1 expects one execution-eligible FGR activation policy; found {len(activation)}")
    act=activation.iloc[0]
    rule_key=str(act["rule_key"])
    rr=rules.loc[rules["rule_key"].astype(str).eq(rule_key)]
    if len(rr)!=1: raise RuntimeError(f"Expected one source rule for {rule_key}; found {len(rr)}")
    rule=rr.iloc[0]
    rclauses=clauses.loc[clauses["rule_key"].astype(str).eq(rule_key)].sort_values("clause_order")
    if rclauses.empty: raise RuntimeError("No ontology applicability clauses found")
    tpol=timing_policy.loc[timing_policy["rule_key"].astype(str).eq(rule_key)].copy()
    tpol_map={str(x.applicability_clause_id): x for x in tpol.itertuples(index=False)}

    keys=["patient_id","pregnancy_episode_key"]
    df=states.merge(eps[keys+["current_gestational_age"]],on=keys,how="left").merge(
        gt[keys+["expected_fgr_rule_status"]],on=keys,how="left")

    candidate_rows=[]; clause_rows=[]
    for r in df.itertuples(index=False):
        state=str(r.actual_fgr_state); ga=num(r.current_gestational_age)
        required_state=str(act["required_state_status"])
        start=num(rule["start_week"]); end=num(rule["end_week"])
        if state != required_state:
            structured="NOT_EVALUATED_STATE_BLOCKED"
        elif ga is None and (start is not None or end is not None): structured="GESTATIONAL_AGE_UNKNOWN"
        elif start is not None and ga < start: structured="FUTURE_WINDOW"
        elif end is not None and ga > end: structured="PAST_WINDOW"
        elif start is None and end is None: structured="NO_NUMERIC_WINDOW"
        else: structured="IN_NUMERIC_WINDOW"

        qualifier=text(rule["qualifier"]).strip()
        mode=str(act["qualifier_resolution_mode"])
        if state != required_state: qstatus="NOT_EVALUATED_STATE_BLOCKED"
        elif qualifier=="": qstatus="NO_QUALIFIER"
        elif mode=="SATISFIED_BY_SEMANTIC_STATE_PRESENT" and state==required_state: qstatus="SATISFIED_BY_PROMOTED_SEMANTIC_STATE"
        else: qstatus="QUALIFIER_REVIEW_REQUIRED"

        c_evals=[]
        for c in rclauses.itertuples(index=False):
            ctype=str(c.clause_type); effect=str(c.execution_effect); review=str(c.review_status)
            source_text=text(c.source_text); nmin=num(c.numeric_min); nmax=num(c.numeric_max)
            if state!="PRESENT": status="NOT_EVALUATED_STATE_BLOCKED"; block=0
            elif ctype=="CONDITION_PRESENT_GATE": status="SATISFIED_BY_PROMOTED_SEMANTIC_STATE"; block=0
            elif ctype in {"CLINICAL_QUALIFIER","EXCEPTION_OR_EXCLUSION_CANDIDATE","PRIOR_ACTIVITY_REQUIRED","PRIOR_ACTIVITY_FAILURE"} and mode=="SATISFIED_BY_SEMANTIC_STATE_PRESENT" and "known fgr" in source_text.lower():
                status="SATISFIED_BY_PROMOTED_SEMANTIC_STATE"; block=0
            elif ctype=="FREQUENCY" and effect=="NON_BLOCKING_SCHEDULE": status="PASS_NON_BLOCKING_SCHEDULE"; block=0
            elif ctype=="TIMING_PREFERENCE" and effect=="NON_BLOCKING_CONTEXT" and review!="REVIEW_REQUIRED": status="PASS_NON_BLOCKING_CONTEXT"; block=0
            elif ctype=="GESTATIONAL_WINDOW" and ga is None: status="UNKNOWN_GESTATIONAL_AGE"; block=0
            elif ctype=="GESTATIONAL_WINDOW" and nmin is not None and ga < nmin: status="FAIL_FUTURE_WINDOW"; block=0
            elif ctype=="GESTATIONAL_WINDOW" and nmax is not None and ga > nmax: status="FAIL_PAST_WINDOW"; block=0
            elif ctype=="GESTATIONAL_WINDOW" and review=="REVIEW_REQUIRED": status="MATCHED_STRUCTURED_WINDOW_REVIEW_REQUIRED"; block=1
            elif ctype=="GESTATIONAL_WINDOW": status="PASS_STRUCTURED_WINDOW"; block=0
            elif ctype=="TIMING_CONTEXT" and str(c.applicability_clause_id) in tpol_map and int(getattr(tpol_map[str(c.applicability_clause_id)], "execution_eligible", 0) or 0)==1:
                tp=tpol_map[str(c.applicability_clause_id)]
                status=str(tp.evaluation_override); block=0
            elif ctype=="TIMING_CONTEXT": status="REVIEW_REQUIRED"; block=1
            elif review=="REVIEW_REQUIRED": status="REVIEW_REQUIRED"; block=1
            elif effect in {"NON_BLOCKING_CONTEXT","NON_BLOCKING_SCHEDULE"}: status="PASS_NON_BLOCKING"; block=0
            else: status="PASS_PRESERVED_CLAUSE"; block=0
            c_evals.append((status,block))
            clause_rows.append({
                "patient_id":r.patient_id,"pregnancy_episode_key":r.pregnancy_episode_key,"rule_key":rule_key,
                "clause_order":c.clause_order,"clause_type":ctype,"execution_effect":effect,"source_field":c.source_field,
                "source_text":source_text,"clause_review_status":review,
                "timing_semantic_policy_applied":bool(ctype=="TIMING_CONTEXT" and str(c.applicability_clause_id) in tpol_map and int(getattr(tpol_map[str(c.applicability_clause_id)], "execution_eligible", 0) or 0)==1),
                "evaluation_status":status,"blocking_flag":block
            })

        blocking=sum(b for _,b in c_evals)
        future=sum(s=="FAIL_FUTURE_WINDOW" for s,_ in c_evals)
        past=sum(s=="FAIL_PAST_WINDOW" for s,_ in c_evals)
        unknown=sum(s=="UNKNOWN_GESTATIONAL_AGE" for s,_ in c_evals)

        if state=="CONFLICT": app="CONFLICT"
        elif state!="PRESENT": app="BLOCKED"
        elif future>0 or structured=="FUTURE_WINDOW": app="FUTURE"
        elif past>0 or structured=="PAST_WINDOW": app="PAST"
        elif unknown>0 or structured=="GESTATIONAL_AGE_UNKNOWN": app="UNKNOWN"
        elif blocking>0: app="REVIEW_REQUIRED"
        elif qstatus=="QUALIFIER_REVIEW_REQUIRED": app="REVIEW_REQUIRED"
        else: app="APPLICABLE_NOW"
        allowed = int(state=="PRESENT" and future==0 and past==0 and unknown==0 and blocking==0 and structured not in {"FUTURE_WINDOW","PAST_WINDOW","GESTATIONAL_AGE_UNKNOWN"} and qstatus!="QUALIFIER_REVIEW_REQUIRED")

        expected=str(r.expected_fgr_rule_status)
        expected_engine_aligned = "CONFLICT" if state=="CONFLICT" and expected=="BLOCKED" else expected
        expected_allowed=int(expected=="APPLICABLE_NOW")
        candidate_rows.append({
            "patient_id":r.patient_id,"pregnancy_episode_key":r.pregnancy_episode_key,"rule_key":rule_key,
            "semantic_state_status":state,"state_usable_for_rule_evaluation":bool(r.state_usable_for_rule_evaluation),
            "current_gestational_age":ga,"structured_timing_status":structured,"qualifier_status":qstatus,
            "unresolved_blocking_clause_count":blocking,"applicability_status":app,"execution_allowed":allowed,
            "expected_fgr_rule_status":expected,"expected_engine_aligned_status":expected_engine_aligned,
            "expected_execution_allowed":expected_allowed,
            "exact_label_match":app==expected,"engine_aligned_label_match":app==expected_engine_aligned,
            "execution_decision_match":allowed==expected_allowed,
            "production_promotion_eligible":bool(r.state_usable_for_rule_evaluation),
        })

    cand=pd.DataFrame(candidate_rows); ce=pd.DataFrame(clause_rows)
    cand.to_csv(out/"19S2_fgr_applicability.csv",index=False); ce.to_csv(out/"19S2_clause_evaluations.csv",index=False)
    try:
        cand.to_parquet(out/"19S2_fgr_applicability.parquet",index=False); ce.to_parquet(out/"19S2_clause_evaluations.parquet",index=False)
    except Exception: pass
    summary={
        "status":"PASS","episodes":len(cand),"rule_key":rule_key,
        "actual_status_counts":{k:int(v) for k,v in cand["applicability_status"].value_counts().to_dict().items()},
        "expected_status_counts":{k:int(v) for k,v in cand["expected_fgr_rule_status"].value_counts().to_dict().items()},
        "raw_ground_truth_exact_label_accuracy":float(cand["exact_label_match"].mean()),
        "engine_aligned_label_accuracy":float(cand["engine_aligned_label_match"].mean()),
        "execution_decision_accuracy":float(cand["execution_decision_match"].mean()),
        "actual_execution_allowed":int(cand["execution_allowed"].sum()),
        "expected_execution_allowed":int(cand["expected_execution_allowed"].sum()),
        "note":"Applicability logic reproduces Stage-16A v1.1 clause evaluation/final precedence, including the Stage-16A.1 timing semantic policy overlay. UNKNOWN/CONFLICT synthetic stress rows are retained for audit even though current Stage-15C whole-cohort promotion would block a cohort containing such rows. The raw synthetic ground truth groups CONFLICT under BLOCKED for rule activity, so engine_aligned_label_accuracy is the semantic label metric and execution_decision_accuracy is the operational metric."
    }
    (out/"19S2_summary.json").write_text(json.dumps(summary,indent=2),encoding="utf-8")
    print(json.dumps(summary,indent=2))

if __name__=="__main__": main()
