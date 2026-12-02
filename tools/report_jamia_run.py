#!/usr/bin/env python3
"""Read the saved run and distinguish execution success from incomplete validation.

This script reports statuses already recorded in research outputs. It does not
recompute clinical results, update labels, or certify independent replication.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

EXPECTED = (
    "step35_test_verifier_fault_injection.py",
    "step11_prepare_synthea_patient_evidence.py",
    "step12_validate_synthea_patient_evidence.py",
    "step38_validate_synthea_semantic_states.py",
    "step39_validate_synthea_rule_applicability.py",
    "step40_validate_synthea_completion.py",
    "step41_score_synthea_validation.py",
    "step42_run_synthea_multimorbidity_tests.py",
)


def inspect(output: Path) -> tuple[dict, int]:
    manifest_file = output / "evaluation_manifest.json"
    if not manifest_file.is_file():
        return {"status": "INCOMPLETE", "reason": "Evaluation manifest not found"}, 2
    manifest = json.loads(manifest_file.read_text(encoding="utf-8-sig"))
    found = {item.get("script"): item for item in manifest.get("steps", [])}
    incomplete = [name for name in EXPECTED if found.get(name, {}).get("status") != "PASS"]
    details = {
        "runner_status": manifest.get("status"),
        "expected_stages": len(EXPECTED),
        "stage_pass_count": len(EXPECTED) - len(incomplete),
        "stages_not_pass": incomplete,
    }
    stage20_file = output / "multimorbidity" / "stage20_metrics.json"
    if stage20_file.is_file():
        stage20 = json.loads(stage20_file.read_text(encoding="utf-8-sig"))
        details["stage20_scientific_status"] = stage20.get("status", "UNREPORTED")
        details["stage20_reference_episode_count"] = stage20.get("deterministic_episode_count")
    else:
        details["stage20_scientific_status"] = "MISSING"
    if incomplete or details["runner_status"] != "PASS_CONTROLLED_SYNTHETIC_ENGINE" or details["stage20_scientific_status"] == "MISSING":
        details["status"] = "INCOMPLETE_OR_NEEDS_REVIEW"
        return details, 2
    details["status"] = "SCRIPT_EXECUTION_COMPLETE_WITH_SCIENTIFIC_REVIEW" if details["stage20_scientific_status"] == "REVIEW" else "SCRIPT_EXECUTION_COMPLETE_CHECK_RESULTS"
    return details, 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--save-json", type=Path, help="Optional path for a local summary JSON")
    args = parser.parse_args(argv)
    try:
        result, status = inspect(args.output_dir.expanduser().resolve())
    except (OSError, json.JSONDecodeError) as exc:
        print(f"Invalid or unreadable evaluation results: {exc}", file=sys.stderr)
        return 2
    formatted = json.dumps(result, indent=2, sort_keys=True)
    print(formatted)
    if args.save_json:
        path = args.save_json.expanduser().resolve()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(formatted + "\n", encoding="utf-8")
    return status


if __name__ == "__main__":
    raise SystemExit(main())
