#!/usr/bin/env python3
"""
Stage 25 - Ontology quality report for the 16C-4 v1.2 export (file-only).

Checks
------
1. SHACL conformance (pySHACL) against ontology_shapes.ttl
2. Competency questions answered by SPARQL over the export
3. PHI scan that is actually checked (v1.2 writes patient_phi_exported=false
   as a constant): no patient/episode predicates or classes, and optionally
   none of a supplied list of identifier values appears as a literal
4. Class counts reconciled against evicore_ontology_full_metadata.json
5. SHA-256 of every export file (for the Zenodo / GitHub release)

OOPS! pitfall scanning is a web tool: upload evicore_ontology_full.owl at
https://oops.linkeddata.es and attach its report to the supplement.

Outputs: <out>/25_ontology_quality_report.json, 25_competency_questions.csv,
         25_shacl_report.ttl, SHA256SUMS_ONTOLOGY_EXPORT.txt
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
from pathlib import Path

from rdflib import Graph, Namespace, RDF, Literal, URIRef

BASE = "https://example.org/evicore/"

CQS = {
    "CQ01_rules_without_applicability_clause": """
        SELECT (COUNT(DISTINCT ?r) AS ?n) WHERE { ?r a ev:CareRule . FILTER NOT EXISTS { ?r ev:hasApplicability ?c } }""",
    "CQ02_rules_without_satisfying_evidence": """
        SELECT (COUNT(DISTINCT ?r) AS ?n) WHERE { ?r a ev:CareRule . FILTER NOT EXISTS { ?r ev:satisfiedBy ?s } }""",
    "CQ03_rules_without_canonical_concept": """
        SELECT (COUNT(DISTINCT ?r) AS ?n) WHERE { ?r a ev:CareRule . FILTER NOT EXISTS { ?r ev:appliesToConcept ?c } }""",
    "CQ04_rules_without_section_page_or_version": """
        SELECT (COUNT(DISTINCT ?r) AS ?n) WHERE { ?r a ev:CareRule .
          FILTER (NOT EXISTS { ?r ev:sectionId ?a } || NOT EXISTS { ?r ev:sourcePage ?b } || NOT EXISTS { ?r ev:guidelineVersion ?v }) }""",
    "CQ05_clauses_by_type_and_review_status": """
        SELECT ?clauseType ?reviewStatus (COUNT(?c) AS ?n) WHERE {
          ?c a ev:ApplicabilityClause ; ev:clauseType ?clauseType .
          OPTIONAL { ?c ev:reviewStatus ?reviewStatus } }
        GROUP BY ?clauseType ?reviewStatus ORDER BY DESC(?n)""",
    "CQ06_rules_by_canonical_family": """
        SELECT ?family (COUNT(DISTINCT ?r) AS ?n) WHERE {
          ?r a ev:CareRule ; ev:appliesToConcept ?c . ?c ev:canonicalFamily ?family }
        GROUP BY ?family ORDER BY DESC(?n)""",
    "CQ07_rules_with_structured_gestational_window": """
        SELECT (COUNT(DISTINCT ?r) AS ?n) WHERE { ?r a ev:CareRule .
          { ?r ev:startWeek ?s } UNION { ?r ev:endWeek ?e } }""",
    "CQ08_external_bindings_by_system_and_status": """
        SELECT ?system ?status (COUNT(DISTINCT ?x) AS ?n) WHERE {
          ?x a ev:ExternalConcept ; ev:codeSystem ?system . OPTIONAL { ?x ev:reviewStatus ?status } }
        GROUP BY ?system ?status ORDER BY DESC(?n)""",
    "CQ09_canonical_concepts_with_no_rule": """
        SELECT (COUNT(DISTINCT ?c) AS ?n) WHERE { ?c a ev:CanonicalClinicalConcept .
          FILTER NOT EXISTS { ?r ev:appliesToConcept ?c } }""",
    "CQ10_distinct_activities": """
        SELECT (COUNT(DISTINCT ?a) AS ?n) WHERE { ?r a ev:CareRule ; ev:activityKey ?a }""",
}

TRACE_CQ = """
SELECT ?rule ?label ?section ?page ?version ?concept WHERE {
  ?rule a ev:CareRule ; ev:cptCodes ?codes ; rdfs:label ?label .
  OPTIONAL { ?rule ev:sectionId ?section } OPTIONAL { ?rule ev:sourcePage ?page }
  OPTIONAL { ?rule ev:guidelineVersion ?version }
  OPTIONAL { ?rule ev:appliesToConcept ?c . ?c rdfs:label ?concept }
  FILTER(CONTAINS(STR(?codes), "%s")) } ORDER BY ?label"""

CLASS_TO_METADATA = {
    "CanonicalClinicalConcept": "canonical_concepts",
    "SemanticConcept": "semantic_parent_concepts",
    "CareRule": "rules",
    "ApplicabilityClause": "applicability_clauses",
    "SatisfyingEvidence": "satisfying_evidence",
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--export-dir", default="ontology_exports_full")
    p.add_argument("--ttl", default="evicore_ontology_full.ttl")
    p.add_argument("--metadata", default="evicore_ontology_full_metadata.json")
    p.add_argument("--shapes", default="ontology_shapes.ttl")
    p.add_argument("--base-iri", default=BASE)
    p.add_argument("--trace-code", default="76820", help="CPT code used for the provenance trace competency question")
    p.add_argument("--forbidden-values-file",
                   help="optional text file, one patient/episode identifier per line; none may appear in the export")
    p.add_argument("--output-dir", default="stage25_output")
    a = p.parse_args()

    exp = Path(a.export_dir)
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)
    g = Graph()
    g.parse(exp / a.ttl, format="turtle")
    EV = Namespace(a.base_iri)
    g.bind("ev", EV)
    init_ns = {"ev": EV, "rdfs": URIRef("http://www.w3.org/2000/01/rdf-schema#")}
    from rdflib.namespace import RDFS
    init_ns["rdfs"] = RDFS

    # 1. SHACL
    shacl = {"available": False}
    try:
        from pyshacl import validate
        shapes = Graph().parse(a.shapes, format="turtle")
        conforms, report_graph, report_text = validate(g, shacl_graph=shapes, inference="none",
                                                       abort_on_first=False, meta_shacl=False)
        report_graph.serialize(destination=str(out / "25_shacl_report.ttl"), format="turtle")
        SH = Namespace("http://www.w3.org/ns/shacl#")
        by_msg = {}
        for r in report_graph.subjects(RDF.type, SH.ValidationResult):
            msg = str(report_graph.value(r, SH.resultMessage) or "")
            path = str(report_graph.value(r, SH.resultPath) or "")
            key = f"{path.replace(a.base_iri, 'ev:')} | {msg}"
            by_msg[key] = by_msg.get(key, 0) + 1
        shacl = {"available": True, "conforms": bool(conforms),
                 "violations": sum(by_msg.values()), "violations_by_path_and_message": by_msg}
    except ImportError:
        shacl = {"available": False, "note": "pip install pyshacl"}

    # 2. Competency questions
    cq_rows = []
    for name, qtext in CQS.items():
        res = list(g.query(qtext, initNs=init_ns))
        for row in res:
            cq_rows.append({"cq": name, **{str(k): (str(v).replace(a.base_iri, "ev:") if v is not None else "")
                                           for k, v in row.asdict().items()}})
        if not res:
            cq_rows.append({"cq": name, "n": "0"})
    trace = list(g.query(TRACE_CQ % a.trace_code, initNs=init_ns))
    for row in trace:
        cq_rows.append({"cq": f"CQ11_trace_code_{a.trace_code}",
                        **{str(k): (str(v).replace(a.base_iri, "ev:") if v is not None else "")
                           for k, v in row.asdict().items()}})
    keys = sorted({k for r in cq_rows for k in r} - {"cq"})
    with open(out / "25_competency_questions.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["cq"] + keys)
        w.writeheader()
        w.writerows(cq_rows)

    # 3. PHI scan
    pat = re.compile(r"patient|episode|mrn|member_?id|birth_?date|dob", re.I)
    phi_predicates = sorted({str(pr) for pr in set(g.predicates()) if pat.search(str(pr).split("/")[-1])})
    phi_classes = sorted({str(c) for c in set(g.objects(None, RDF.type)) if pat.search(str(c).split("/")[-1])})
    forbidden_hits = 0
    forbidden_checked = 0
    if a.forbidden_values_file:
        vals = {v.strip() for v in Path(a.forbidden_values_file).read_text(encoding="utf-8").splitlines() if v.strip()}
        forbidden_checked = len(vals)
        # Search every RDF term, not only literals. This catches identifiers
        # embedded in literals or URIRefs.
        for s, p_, o in g:
            for term in (s, p_, o):
                text = str(term).strip()
                if text in vals or any(v in text for v in vals):
                    forbidden_hits += 1
    phi = {"patient_like_predicates": phi_predicates, "patient_like_classes": phi_classes,
           "forbidden_values_checked": forbidden_checked, "forbidden_value_hits": forbidden_hits,
           "status": "PASS" if not phi_predicates and not phi_classes and forbidden_hits == 0 else "REVIEW"}

    # 4. Count reconciliation
    meta_path = exp / a.metadata
    meta_counts = json.loads(meta_path.read_text(encoding="utf-8")).get("counts", {}) if meta_path.exists() else {}
    recon = []
    for cls, key in CLASS_TO_METADATA.items():
        n = len(set(g.subjects(RDF.type, EV[cls])))
        exp_n = meta_counts.get(key)
        recon.append({"class": cls, "triples_count": n, "metadata_count": exp_n,
                      "status": ("REVIEW" if exp_n is None else
                                 ("PASS" if int(exp_n) == n else "FAIL"))})
    rdf_expected = meta_counts.get("rdf_triples")
    recon.append({"class": "RDF triples", "triples_count": len(g), "metadata_count": rdf_expected,
                  "status": ("REVIEW" if rdf_expected is None else
                             ("PASS" if int(rdf_expected) == len(g) else "FAIL"))})

    # 5. Hashes
    sums = []
    for f in sorted(exp.iterdir()):
        if f.is_file() and not f.name.startswith("SHA256SUMS"):
            sums.append(f"{sha256(f)}  {f.name}")
    (out / "SHA256SUMS_ONTOLOGY_EXPORT.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    cq_simple = {r["cq"]: r.get("n") for r in cq_rows if "n" in r and not r["cq"].startswith(("CQ05", "CQ06", "CQ08"))}

    # These four questions are integrity gates for this study: every care rule
    # should have applicability, satisfying evidence, a canonical concept,
    # and section/page/version provenance.
    critical_cqs = [
        "CQ01_rules_without_applicability_clause",
        "CQ02_rules_without_satisfying_evidence",
        "CQ03_rules_without_canonical_concept",
        "CQ04_rules_without_section_page_or_version",
    ]
    critical_cq_results = {}
    for key in critical_cqs:
        raw = cq_simple.get(key)
        try:
            n = int(str(raw))
        except Exception:
            n = None
        critical_cq_results[key] = {
            "count": n,
            "status": "PASS" if n == 0 else "REVIEW",
        }

    shacl_ok = bool(shacl.get("available")) and bool(shacl.get("conforms"))
    cq_ok = all(v["status"] == "PASS" for v in critical_cq_results.values())
    recon_ok = all(x["status"] == "PASS" for x in recon)

    report = {
        "status": "PASS" if (shacl_ok and phi["status"] == "PASS" and cq_ok and recon_ok) else "REVIEW",
        "export_dir": str(exp.resolve()), "triples": len(g),
        "shacl": shacl, "competency_questions": cq_simple,
        "critical_competency_questions": critical_cq_results,
        "trace_code": a.trace_code, "trace_rows": len(trace),
        "phi_scan": phi, "count_reconciliation": recon,
        "sha256_manifest": str((out / "SHA256SUMS_ONTOLOGY_EXPORT.txt").resolve()),
        "note": "OOPS! pitfall scan must be run separately on the .owl file (web tool).",
    }
    (out / "25_ontology_quality_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")

    print(f"Stage 25 ontology quality: {report['status']}")
    print(f"Triples: {len(g):,}")
    if shacl.get("available"):
        print(f"SHACL conforms: {shacl['conforms']}  violations: {shacl['violations']}")
        for k, v in sorted(shacl["violations_by_path_and_message"].items(), key=lambda kv: -kv[1])[:10]:
            print(f"   {v:>5}  {k}")
    for k, v in cq_simple.items():
        print(f"  {k:<48} {v}")
    print("Critical competency-question gates:")
    for k, v in critical_cq_results.items():
        print(f"  {k:<48} count={v['count']}  {v['status']}")
    print(f"  Trace for CPT {a.trace_code}: {len(trace)} rule row(s)")
    print(f"PHI scan: {phi['status']}  predicates={phi_predicates or 'none'}")
    for x in recon:
        print(f"  {x['class']:<26} export={x['triples_count']:<7} metadata={x['metadata_count']}  {x['status']}")
    print(f"Outputs in {out.resolve()}")


if __name__ == "__main__":
    main()
