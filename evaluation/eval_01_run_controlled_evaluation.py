#!/usr/bin/env python3
"""Run available evaluation components with explicit public/synthetic inputs.

The offline mode is only a software smoke test, not clinical validation.
The public mode uses the frozen, reviewed rule snapshot supplied by the user.
Failures stop the run. This script never invents success metrics or run IDs.
"""
from __future__ import annotations
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PIPE = ROOT / "pipeline"


def digest(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def run(script: str, args: list[str], destination: Path, report: list[dict]) -> None:
    command = [sys.executable, str(PIPE / script), *[str(x) for x in args]]
    result = subprocess.run(command, cwd=str(PIPE), text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, check=False)
    logfile = destination / (script.removesuffix('.py') + '.log')
    logfile.write_text(result.stdout, encoding="utf-8")
    report.append({"script": script, "exit_code": result.returncode,
                   "log": logfile.name, "status": "PASS" if result.returncode == 0 else "FAIL"})
    print(f"{script}: {'PASS' if result.returncode == 0 else 'FAIL'}; log={logfile}")
    if result.returncode:
        raise RuntimeError(f"{script} exited {result.returncode}. Inspect {logfile}")


def table_exists(directory: Path, stem: str) -> bool:
    return any((directory / (stem + ext)).is_file() for ext in ('.csv', '.parquet'))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode', choices=('offline', 'public'), required=True)
    parser.add_argument('--output-dir', required=True)
    parser.add_argument('--synthea-csv-dir', help='Original Synthea CSV folder, containing patients.csv')
    parser.add_argument('--overlay', help='Prespecified, independently reviewed scenario table')
    parser.add_argument('--snapshot-dir', help='Fresh, read-only source rule reference exported by step37')
    parser.add_argument('--reference-date', default='2026-09-19')
    parser.add_argument('--validation-run-id', help='Unique identifier for this new public-source run')
    parser.add_argument('--ontology-export-dir', help='Optional fresh ontology export for step36')
    parser.add_argument('--ontology-shapes', help='Required with ontology-export-dir')
    args = parser.parse_args()
    out = Path(args.output_dir).resolve()
    if out == ROOT or ROOT in out.parents and any(p.name == 'pipeline' for p in out.parents):
        parser.error('Do not write results into the pipeline source folder')
    out.mkdir(parents=True, exist_ok=True)
    report: list[dict] = []
    inputs: dict[str, dict] = {}
    status = 'FAILED'
    try:
        run('step35_test_verifier_fault_injection.py',
            ['--self-test', '--stage16c3-module', str(PIPE / 'step30_run_governed_query_and_verifier.py'),
             '--output-dir', str(out / 'step35_offline_fixture')], out, report)
        if args.ontology_export_dir:
            if not args.ontology_shapes:
                parser.error('--ontology-shapes is required with --ontology-export-dir')
            run('step36_validate_ontology_quality.py',
                ['--export-dir', str(Path(args.ontology_export_dir).resolve()),
                 '--shapes', str(Path(args.ontology_shapes).resolve()),
                 '--output-dir', str(out / 'step36_ontology')], out, report)
        if args.mode == 'public':
            required = {'synthea_csv_dir': args.synthea_csv_dir, 'overlay': args.overlay,
                        'snapshot_dir': args.snapshot_dir, 'validation_run_id': args.validation_run_id}
            missing = [key for key, val in required.items() if not val]
            if missing:
                parser.error('Public mode needs ' + ', '.join('--' + k.replace('_', '-') for k in missing))
            source = Path(args.synthea_csv_dir).resolve()
            overlay = Path(args.overlay).resolve()
            snapshot = Path(args.snapshot_dir).resolve()
            for file in (source / 'patients.csv', overlay):
                if not file.is_file():
                    raise FileNotFoundError(file)
            needed = ('fgr_semantic_profile', 'fgr_profile_requirements', 'activation_policy',
                      'source_rules', 'applicability_clauses', 'timing_policy', 'satisfying_evidence')
            missing_tables = [name for name in needed if not table_exists(snapshot, name)]
            if missing_tables:
                raise FileNotFoundError('Missing validated snapshot tables: ' + ', '.join(missing_tables)
                                     + '. Export using step37 from a new public-source governed run.')
            for p in (source / 'patients.csv', overlay):
                inputs[str(p)] = {'sha256': digest(p), 'bytes': p.stat().st_size}
            for stem in needed:
                p = next(snapshot / (stem + ext) for ext in ('.parquet', '.csv')
                         if (snapshot / (stem + ext)).exists())
                inputs[str(p)] = {'sha256': digest(p), 'bytes': p.stat().st_size}
            prepared = out / 'synthea_inputs'
            run('step11_prepare_synthea_patient_evidence.py',
                ['--synthea-csv-dir', str(source), '--overlay', str(overlay),
                 '--validation-run-id', args.validation_run_id, '--reference-date', args.reference_date,
                 '--output-dir', str(prepared)], out, report)
            run('step12_validate_synthea_patient_evidence.py', ['--dir', str(prepared)], out, report)
            states = out / 'states'; applicability = out / 'applicability'; completion = out / 'completion'
            evidence = prepared / 'synthea_validation_evidence.csv'
            truth = prepared / 'synthea_validation_ground_truth.csv'
            episodes = prepared / 'synthea_validation_episodes.csv'
            run('step38_validate_synthea_semantic_states.py',
                ['--evidence-file', str(evidence), '--ground-truth-file', str(truth),
                 '--snapshot-dir', str(snapshot), '--output-dir', str(states)], out, report)
            run('step39_validate_synthea_rule_applicability.py',
                ['--state-file', str(states / '19S1_fgr_semantic_states.csv'), '--episodes-file', str(episodes),
                 '--ground-truth-file', str(truth), '--snapshot-dir', str(snapshot),
                 '--output-dir', str(applicability)], out, report)
            run('step40_validate_synthea_completion.py',
                ['--applicability-file', str(applicability / '19S2_fgr_applicability.csv'),
                 '--evidence-file', str(evidence), '--ground-truth-file', str(truth),
                 '--snapshot-dir', str(snapshot), '--output-dir', str(completion)], out, report)
            collected = out / 'stage19_results'; collected.mkdir(exist_ok=True)
            # Step41 uses the stable output names from steps38-40.
            for folder, name in ((states, '19S1_fgr_semantic_states.csv'),
                                 (applicability, '19S2_fgr_applicability.csv'),
                                 (completion, '19S3_fgr_completion.csv')):
                import shutil
                shutil.copy2(folder / name, collected / name)
            run('step41_score_synthea_validation.py',
                ['--results-dir', str(collected), '--output-dir', str(out / 'scores')], out, report)
            run('step42_run_synthea_multimorbidity_tests.py',
                ['--evidence-file', str(evidence), '--ground-truth-file', str(truth),
                 '--output-dir', str(out / 'multimorbidity')], out, report)
        status = 'PASS_OFFLINE_FIXTURE_ONLY' if args.mode == 'offline' else 'PASS_CONTROLLED_SYNTHETIC_ENGINE'
    except Exception as exc:
        print(f'FAILED: {exc}', file=sys.stderr)
        return_code = 1
    else:
        return_code = 0
    finally:
        manifest = {'status': status, 'mode': args.mode,
                    'date_utc': dt.datetime.now(dt.timezone.utc).isoformat(),
                    'python': sys.version.split()[0], 'steps': report, 'inputs': inputs,
                    'limitations': ['No independent clinician labels or adjudicated reference.',
                                    'Step35 --self-test is an engineered fixture, not a live LLM study.',
                                    'Step38-42 are file-based controlled evaluations, not full SQL serving.',
                                    'A verified source snapshot is required for public evaluation.']}
        (out / 'evaluation_manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    return return_code

if __name__ == '__main__':
    sys.exit(main())
