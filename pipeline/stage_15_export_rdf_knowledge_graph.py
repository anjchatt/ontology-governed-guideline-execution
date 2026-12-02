#!/usr/bin/env python3
"""
Stage 16C-4 v1.2 - Full reusable eviCore ontology export.

Why v1.1
--------
The first export correctly emitted rules, clauses, satisfying evidence,
external bindings, and the 16 Stage-14C semantic parent concepts, but it did
not export the 424 Stage-14A canonical source concepts as first-class ontology
concepts. This version exports BOTH layers.

No patient-specific rows are exported.
SQL Server GraphDB remains the operational source of truth.

Outputs
-------
- evicore_ontology_full.ttl
- evicore_ontology_full.owl
- evicore_knowledge_graph_full.graphml
- evicore_ontology_full_metadata.json
- evicore_graph_full_validation_report.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

import networkx as nx
import pyodbc
from azure.identity import DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from rdflib import Graph, Namespace, RDF, RDFS, OWL, Literal, URIRef

BASE = "https://example.org/evicore/"


def parse_args():
    p = argparse.ArgumentParser()
    p.add_argument("--ontology-run-id", required=True)
    p.add_argument("--ontology-extension-run-id", required=True)
    p.add_argument("--semantic-run-id", required=True)
    p.add_argument("--output-dir", default="./ontology_exports_full")
    p.add_argument(
        "--key-vault-url",
        default=os.getenv("KEYVAULT_URL"),
        required=os.getenv("KEYVAULT_URL") is None,
    )
    p.add_argument(
        "--sql-connection-secret",
        default=os.getenv("AZURE_SQL_CONNECTION_SECRET"),
        required=os.getenv("AZURE_SQL_CONNECTION_SECRET") is None,
    )
    p.add_argument("--managed-identity-client-id", default=os.getenv("AZURE_CLIENT_ID"))
    return p.parse_args()


def connect(a):
    cred = DefaultAzureCredential(
        managed_identity_client_id=a.managed_identity_client_id,
        exclude_interactive_browser_credential=True,
    )
    conn_str = SecretClient(
        vault_url=a.key_vault_url, credential=cred
    ).get_secret(a.sql_connection_secret).value
    return pyodbc.connect(conn_str)


def rows(cur, sql, *params):
    cur.execute(sql, *params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


def one(cur, sql, *params):
    cur.execute(sql, *params)
    r = cur.fetchone()
    if r is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, r))


def slug(x):
    return re.sub(r"[^A-Za-z0-9_.~-]+", "_", str(x or "unknown"))


def add_lit(g, s, p, value):
    if value is not None and str(value) != "":
        g.add((s, p, Literal(value)))


def nx_node(nxg, uri, **attrs):
    clean = {k: "" if v is None else str(v) for k, v in attrs.items()}
    nxg.add_node(str(uri), **clean)


def nx_edge(nxg, s, t, relation, **attrs):
    clean = {"relation": str(relation)}
    clean.update({k: "" if v is None else str(v) for k, v in attrs.items()})
    nxg.add_edge(str(s), str(t), **clean)


def main():
    a = parse_args()
    out = Path(a.output_dir)
    out.mkdir(parents=True, exist_ok=True)

    conn = connect(a)
    cur = conn.cursor()

    ontology = one(
        cur,
        """
        SELECT baseline_run_id,applicability_run_id,status,
               source_concept_count,concept_profile_count,
               explicit_evidence_requirement_count,
               source_rule_count,applicability_clause_count,
               validation_error_count
        FROM graph.ac_ontology_run
        WHERE ontology_run_id=?;
        """,
        a.ontology_run_id,
    )
    if not ontology:
        raise RuntimeError("Ontology run not found.")
    if ontology["status"] != "EVICORE_ONTOLOGY_READY" or int(ontology["validation_error_count"] or 0) != 0:
        raise RuntimeError("Ontology run is not clean.")

    baseline = str(ontology["baseline_run_id"])

    ext = one(
        cur,
        """
        SELECT ontology_run_id,status,satisfying_evidence_count,
               external_binding_count,validation_error_count
        FROM graph.ac_ontology_extension_run
        WHERE extension_run_id=?;
        """,
        a.ontology_extension_run_id,
    )
    if not ext:
        raise RuntimeError("Ontology extension run not found.")
    if str(ext["ontology_run_id"]).lower() != a.ontology_run_id.lower():
        raise RuntimeError("Ontology extension does not belong to the requested ontology run.")
    if ext["status"] != "ONTOLOGY_EXTENSION_READY" or int(ext["validation_error_count"] or 0) != 0:
        raise RuntimeError("Ontology extension is not clean.")

    semrun = one(
        cur,
        """
        SELECT ontology_run_id,ontology_extension_run_id,baseline_run_id,status,
               semantic_parent_count AS semantic_concept_count,
               source_semantic_relationship_count AS semantic_relationship_count,
               validation_error_count
        FROM graph.ac_semantic_consolidation_run
        WHERE semantic_run_id=?;
        """,
        a.semantic_run_id,
    )
    if not semrun:
        raise RuntimeError("Semantic consolidation run not found.")
    if str(semrun["ontology_run_id"]).lower() != a.ontology_run_id.lower():
        raise RuntimeError("Semantic run does not belong to requested ontology run.")
    if str(semrun["ontology_extension_run_id"]).lower() != a.ontology_extension_run_id.lower():
        raise RuntimeError("Semantic run does not belong to requested ontology extension.")
    if semrun["status"] != "SEMANTIC_CONSOLIDATION_READY" or int(semrun["validation_error_count"] or 0) != 0:
        raise RuntimeError("Semantic consolidation run is not clean.")

    canonical = rows(
        cur,
        """
        SELECT
          canonical_condition_code,canonical_condition_name,
          canonical_family,subtype,mapping_status,clinical_review_status,
          source_of_decision,note
        FROM graph.ac_canonical_condition
        WHERE run_id=?
        ORDER BY canonical_condition_code;
        """,
        baseline,
    )

    canonical_maps = rows(
        cur,
        """
        SELECT
          condition_key,canonical_condition_code,relationship_type,
          mapping_status,mapping_method,review_required,note
        FROM graph.ac_condition_canonical_map
        WHERE run_id=?
        ORDER BY condition_key;
        """,
        baseline,
    )

    semantic = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_semantic_concept
        WHERE semantic_run_id=?
        ORDER BY semantic_concept_code;
        """,
        a.semantic_run_id,
    )

    semantic_rels = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_source_semantic_relationship
        WHERE semantic_run_id=?
        ORDER BY source_condition_key,target_semantic_concept_code;
        """,
        a.semantic_run_id,
    )

    concept_rels = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_concept_relationship
        WHERE ontology_run_id=?
        ORDER BY source_concept_code,target_concept_code,relationship_type;
        """,
        a.ontology_run_id,
    )

    evidence_requirements = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_concept_evidence_requirement
        WHERE ontology_run_id=?
        ORDER BY canonical_condition_code,requirement_kind,evidence_requirement_id;
        """,
        a.ontology_run_id,
    )

    rules = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_source_rule
        WHERE run_id=?
        ORDER BY rule_key;
        """,
        baseline,
    )

    rule_concepts = rows(
        cur,
        """
        SELECT DISTINCT
          rec.rule_key,
          m.canonical_condition_code,
          rec.resolved_condition_key
        FROM graph.ac_rule_condition_reconciliation rec
        JOIN graph.ac_condition_canonical_map m
          ON m.run_id=rec.run_id
         AND m.condition_key=rec.resolved_condition_key
        WHERE rec.run_id=?
          AND rec.resolution_status='RESOLVED'
        ORDER BY rec.rule_key,m.canonical_condition_code;
        """,
        baseline,
    )

    clauses = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_rule_applicability_clause
        WHERE ontology_run_id=?
        ORDER BY rule_key,clause_order;
        """,
        a.ontology_run_id,
    )

    satisfying = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_rule_satisfying_evidence
        WHERE extension_run_id=?
        ORDER BY rule_key;
        """,
        a.ontology_extension_run_id,
    )

    bindings = rows(
        cur,
        """
        SELECT *
        FROM graph.ac_external_concept_binding
        WHERE extension_run_id=?
        ORDER BY local_entity_type,local_entity_code,code_system,code;
        """,
        a.ontology_extension_run_id,
    )

    EV = Namespace(BASE)
    g = Graph()
    g.bind("ev", EV)
    g.bind("owl", OWL)
    g.bind("rdfs", RDFS)

    # Ontology metadata
    ontology_uri = EV["ontology"]
    g.add((ontology_uri, RDF.type, OWL.Ontology))
    add_lit(g, ontology_uri, EV.ontologyRunId, a.ontology_run_id)
    add_lit(g, ontology_uri, EV.ontologyExtensionRunId, a.ontology_extension_run_id)
    add_lit(g, ontology_uri, EV.semanticRunId, a.semantic_run_id)
    add_lit(g, ontology_uri, EV.baselineRunId, baseline)

    classes = [
        "CanonicalClinicalConcept",
        "SemanticConcept",
        "CareRule",
        "ApplicabilityClause",
        "EvidenceRequirement",
        "SatisfyingEvidence",
        "ExternalConcept",
        "SourceConditionOccurrence",
    ]
    for c in classes:
        g.add((EV[c], RDF.type, OWL.Class))

    nxg = nx.MultiDiGraph()

    canonical_uri = {}
    for c in canonical:
        code = str(c["canonical_condition_code"])
        u = EV["canonical/" + slug(code)]
        canonical_uri[code] = u
        g.add((u, RDF.type, EV.CanonicalClinicalConcept))
        g.add((u, RDFS.label, Literal(c["canonical_condition_name"])))
        add_lit(g, u, EV.canonicalCode, code)
        add_lit(g, u, EV.canonicalFamily, c.get("canonical_family"))
        add_lit(g, u, EV.subtype, c.get("subtype"))
        add_lit(g, u, EV.mappingStatus, c.get("mapping_status"))
        add_lit(g, u, EV.clinicalReviewStatus, c.get("clinical_review_status"))
        add_lit(g, u, EV.sourceOfDecision, c.get("source_of_decision"))
        add_lit(g, u, EV.note, c.get("note"))
        nx_node(
            nxg, u,
            kind="CanonicalClinicalConcept",
            label=c["canonical_condition_name"],
            code=code,
            review_status=c.get("clinical_review_status"),
            execution_layer="STAGE14A",
        )

    # Source condition occurrence -> canonical concept.
    for m in canonical_maps:
        src = EV["source-condition/" + slug(m["condition_key"])]
        tgt = canonical_uri.get(str(m["canonical_condition_code"]))
        g.add((src, RDF.type, EV.SourceConditionOccurrence))
        add_lit(g, src, EV.sourceConditionKey, m["condition_key"])
        add_lit(g, src, EV.mappingStatus, m.get("mapping_status"))
        add_lit(g, src, EV.mappingMethod, m.get("mapping_method"))
        if tgt:
            g.add((src, EV[m["relationship_type"]], tgt))
        nx_node(nxg, src, kind="SourceConditionOccurrence", label=m["condition_key"])
        if tgt:
            nx_edge(nxg, src, tgt, m["relationship_type"], mapping_status=m.get("mapping_status"))

    semantic_uri = {}
    for c in semantic:
        code = str(c["semantic_concept_code"])
        u = EV["semantic/" + slug(code)]
        semantic_uri[code] = u
        g.add((u, RDF.type, EV.SemanticConcept))
        g.add((u, RDFS.label, Literal(c["semantic_concept_name"])))
        add_lit(g, u, EV.semanticConceptCode, code)
        add_lit(g, u, EV.semanticConceptType, c.get("semantic_concept_type"))
        add_lit(g, u, EV.conceptScope, c.get("concept_scope"))
        add_lit(g, u, EV.clinicalReviewStatus, c.get("clinical_review_status"))
        add_lit(g, u, EV.executionEligible, int(c.get("execution_eligible") or 0))
        add_lit(g, u, EV.decisionMethod, c.get("decision_method"))
        add_lit(g, u, EV.decisionBasis, c.get("decision_basis"))
        nx_node(
            nxg, u,
            kind="SemanticConcept",
            label=c["semantic_concept_name"],
            code=code,
            review_status=c.get("clinical_review_status"),
            execution_layer="STAGE14C",
        )

    # Stage-14C source canonical concept -> semantic parent.
    for r in semantic_rels:
        src_code = str(r["source_concept_code"])
        src = canonical_uri.get(src_code, EV["canonical/" + slug(src_code)])
        tgt = semantic_uri.get(str(r["target_semantic_concept_code"]))
        if tgt:
            g.add((src, EV[r["relationship_type"]], tgt))
            nx_edge(
                nxg, src, tgt, r["relationship_type"],
                source_role=r.get("source_role"),
                review_status=r.get("relationship_review_status"),
                execution_eligible=r.get("execution_eligible"),
            )

    # Stage-14A concept-to-concept relationships, currently may be zero.
    for r in concept_rels:
        src = canonical_uri.get(str(r["source_concept_code"]))
        tgt = canonical_uri.get(str(r["target_concept_code"]))
        if src and tgt:
            g.add((src, EV[r["relationship_type"]], tgt))
            nx_edge(
                nxg, src, tgt, r["relationship_type"],
                review_status=r.get("review_status"),
                execution_eligible=r.get("execution_eligible"),
            )

    # Execution profiles and explicit evidence requirements.
    profile_count = 0
    explicit_evidence_count = 0
    for e in evidence_requirements:
        concept = canonical_uri.get(str(e["canonical_condition_code"]))
        if e["requirement_kind"] == "EXECUTION_PROFILE":
            profile_count += 1
            if concept:
                add_lit(g, concept, EV.executionProfile, e.get("execution_profile"))
                add_lit(g, concept, EV.executionEligible, int(e.get("execution_eligible") or 0))
                add_lit(g, concept, EV.evidenceReviewStatus, e.get("review_status"))
            continue

        explicit_evidence_count += 1
        u = EV["evidence-requirement/" + slug(e["evidence_requirement_id"])]
        g.add((u, RDF.type, EV.EvidenceRequirement))
        add_lit(g, u, EV.requirementKind, e.get("requirement_kind"))
        add_lit(g, u, EV.executionProfile, e.get("execution_profile"))
        add_lit(g, u, EV.evidenceCode, e.get("evidence_code"))
        add_lit(g, u, EV.evidenceType, e.get("evidence_type"))
        add_lit(g, u, EV.comparisonOperator, e.get("comparison_operator"))
        add_lit(g, u, EV.expectedValue, e.get("expected_value"))
        add_lit(g, u, EV.numericMin, e.get("numeric_min"))
        add_lit(g, u, EV.numericMax, e.get("numeric_max"))
        add_lit(g, u, EV.temporalScope, e.get("temporal_scope"))
        add_lit(g, u, EV.reviewStatus, e.get("review_status"))
        add_lit(g, u, EV.executionEligible, int(e.get("execution_eligible") or 0))
        nx_node(
            nxg, u,
            kind="EvidenceRequirement",
            label=e.get("evidence_code") or e.get("requirement_kind"),
        )
        if concept:
            g.add((concept, EV.requiresEvidence, u))
            nx_edge(nxg, concept, u, "REQUIRES_EVIDENCE")

    rule_uri = {}
    for r in rules:
        rk = str(r["rule_key"])
        u = EV["rule/" + slug(rk)]
        rule_uri[rk] = u
        g.add((u, RDF.type, EV.CareRule))
        g.add((u, RDFS.label, Literal(r.get("test_name") or rk)))
        add_lit(g, u, EV.ruleKey, rk)
        add_lit(g, u, EV.activityKey, r.get("activity_key"))
        add_lit(g, u, EV.cptCodes, r.get("cpt_codes_json"))
        add_lit(g, u, EV.startWeek, r.get("start_week"))
        add_lit(g, u, EV.endWeek, r.get("end_week"))
        add_lit(g, u, EV.timingText, r.get("timing_text"))
        add_lit(g, u, EV.frequency, r.get("frequency"))
        add_lit(g, u, EV.qualifier, r.get("qualifier"))
        add_lit(g, u, EV.sectionId, r.get("section_id"))
        add_lit(g, u, EV.policyCode, r.get("policy_code"))
        add_lit(g, u, EV.sourcePage, r.get("source_page"))
        add_lit(g, u, EV.guidelineVersion, r.get("guideline_version"))
        nx_node(
            nxg, u,
            kind="CareRule",
            label=r.get("test_name") or rk,
            rule_key=rk,
        )

    for rc in rule_concepts:
        ru = rule_uri.get(str(rc["rule_key"]))
        cu = canonical_uri.get(str(rc["canonical_condition_code"]))
        if ru and cu:
            g.add((ru, EV.appliesToConcept, cu))
            nx_edge(
                nxg, ru, cu, "APPLIES_TO_CONCEPT",
                resolved_condition_key=rc.get("resolved_condition_key"),
            )

    for c in clauses:
        u = EV["clause/" + slug(c["applicability_clause_id"])]
        ru = rule_uri.get(str(c["rule_key"]))
        g.add((u, RDF.type, EV.ApplicabilityClause))
        add_lit(g, u, EV.clauseOrder, c.get("clause_order"))
        add_lit(g, u, EV.clauseType, c.get("clause_type"))
        add_lit(g, u, EV.executionEffect, c.get("execution_effect"))
        add_lit(g, u, EV.evidenceCode, c.get("evidence_code"))
        add_lit(g, u, EV.comparisonOperator, c.get("comparison_operator"))
        add_lit(g, u, EV.expectedValue, c.get("expected_value"))
        add_lit(g, u, EV.numericMin, c.get("numeric_min"))
        add_lit(g, u, EV.numericMax, c.get("numeric_max"))
        add_lit(g, u, EV.sourceField, c.get("source_field"))
        add_lit(g, u, EV.sourceText, c.get("source_text"))
        add_lit(g, u, EV.reviewStatus, c.get("review_status"))
        add_lit(g, u, EV.decisionMethod, c.get("decision_method"))
        add_lit(g, u, EV.decisionBasis, c.get("decision_basis"))
        nx_node(nxg, u, kind="ApplicabilityClause", label=c.get("clause_type"))
        if ru:
            g.add((ru, EV.hasApplicability, u))
            nx_edge(nxg, ru, u, "HAS_APPLICABILITY", clause_order=c.get("clause_order"))

    for s in satisfying:
        u = EV["satisfying/" + slug(s["satisfying_evidence_id"])]
        ru = rule_uri.get(str(s["rule_key"]))
        g.add((u, RDF.type, EV.SatisfyingEvidence))
        add_lit(g, u, EV.evidenceType, s.get("evidence_type"))
        add_lit(g, u, EV.codeSystem, s.get("code_system"))
        add_lit(g, u, EV.codes, s.get("codes_json"))
        add_lit(g, u, EV.completionSignal, s.get("completion_signal"))
        add_lit(g, u, EV.temporalRelation, s.get("temporal_relation"))
        add_lit(g, u, EV.startWeek, s.get("start_week"))
        add_lit(g, u, EV.endWeek, s.get("end_week"))
        add_lit(g, u, EV.timingText, s.get("timing_text"))
        add_lit(g, u, EV.frequency, s.get("frequency"))
        add_lit(g, u, EV.reviewStatus, s.get("review_status"))
        add_lit(g, u, EV.executionEligible, int(s.get("execution_eligible") or 0))
        nx_node(nxg, u, kind="SatisfyingEvidence", label=s.get("evidence_type"))
        if ru:
            g.add((ru, EV.satisfiedBy, u))
            nx_edge(nxg, ru, u, "SATISFIED_BY")

    for b in bindings:
        local_type = str(b["local_entity_type"])
        local_code = str(b["local_entity_code"])
        if local_type == "CLINICAL_CONCEPT" and local_code in canonical_uri:
            local = canonical_uri[local_code]
        elif local_type == "ACTION":
            local = EV["action/" + slug(local_code)]
        else:
            local = EV["local/" + slug(local_type) + "/" + slug(local_code)]

        extu = (
            URIRef(str(b["concept_uri"]))
            if b.get("concept_uri")
            else EV["external/" + slug(b["code_system"]) + "/" + slug(b["code"])]
        )
        g.add((extu, RDF.type, EV.ExternalConcept))
        add_lit(g, extu, RDFS.label, b.get("display_name") or b["code"])
        add_lit(g, extu, EV.codeSystem, b.get("code_system"))
        add_lit(g, extu, EV.code, b.get("code"))
        add_lit(g, extu, EV.vocabularyVersion, b.get("vocabulary_version"))
        add_lit(g, extu, EV.mappingRelation, b.get("mapping_relation"))
        add_lit(g, extu, EV.reviewStatus, b.get("review_status"))
        g.add((local, EV.boundTo, extu))
        nx_node(nxg, local, kind=local_type, label=local_code)
        nx_node(nxg, extu, kind="ExternalConcept", label=b.get("display_name") or b["code"])
        nx_edge(
            nxg, local, extu, "BOUND_TO",
            code_system=b.get("code_system"),
            mapping_relation=b.get("mapping_relation"),
            review_status=b.get("review_status"),
        )

    ttl = out / "evicore_ontology_full.ttl"
    owl = out / "evicore_ontology_full.owl"
    graphml = out / "evicore_knowledge_graph_full.graphml"

    g.serialize(destination=str(ttl), format="turtle")
    g.serialize(destination=str(owl), format="xml")
    nx.write_graphml(nxg, str(graphml))

    counts = {
        "canonical_concepts": len(canonical),
        "semantic_parent_concepts": len(semantic),
        "total_concept_layer_nodes": len(canonical) + len(semantic),
        "source_to_canonical_mappings": len(canonical_maps),
        "source_to_semantic_relationships": len(semantic_rels),
        "canonical_concept_relationships": len(concept_rels),
        "execution_profiles": profile_count,
        "explicit_evidence_requirements": explicit_evidence_count,
        "rules": len(rules),
        "rule_to_canonical_links": len(rule_concepts),
        "applicability_clauses": len(clauses),
        "satisfying_evidence": len(satisfying),
        "external_bindings": len(bindings),
        "rdf_triples": len(g),
        "graphml_nodes": nxg.number_of_nodes(),
        "graphml_edges": nxg.number_of_edges(),
    }

    validation = []
    def check(name, actual, expected):
        validation.append({
            "check": name,
            "actual": int(actual),
            "expected": int(expected),
            "status": "PASS" if int(actual) == int(expected) else "FAIL",
        })

    check("canonical_concepts", len(canonical), ontology["source_concept_count"])
    check("semantic_parent_concepts", len(semantic), semrun["semantic_concept_count"])
    check("execution_profiles", profile_count, ontology["concept_profile_count"])
    check("explicit_evidence_requirements", explicit_evidence_count, ontology["explicit_evidence_requirement_count"])
    check("rules", len(rules), ontology["source_rule_count"])
    check("applicability_clauses", len(clauses), ontology["applicability_clause_count"])
    check("satisfying_evidence", len(satisfying), ext["satisfying_evidence_count"])
    check("external_bindings", len(bindings), ext["external_binding_count"])

    failed = [x for x in validation if x["status"] != "PASS"]
    report = {
        "status": "PASS" if not failed else "FAIL",
        "patient_phi_exported": False,
        "full_canonical_layer_exported": len(canonical) > 0,
        "semantic_parent_layer_exported": len(semantic) > 0,
        "counts": counts,
        "validation_checks": validation,
    }
    metadata = {
        "ontology_run_id": a.ontology_run_id,
        "ontology_extension_run_id": a.ontology_extension_run_id,
        "semantic_run_id": a.semantic_run_id,
        "baseline_run_id": baseline,
        "contains_patient_phi": False,
        "export_version": "16C4-v1.2-full",
        "counts": counts,
    }

    (out / "evicore_ontology_full_metadata.json").write_text(
        json.dumps(metadata, indent=2, default=str), encoding="utf-8"
    )
    (out / "evicore_graph_full_validation_report.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )

    print("PASS: Stage 16C-4 v1.2 full ontology export created." if not failed
          else "FAIL: Stage 16C-4 v1.2 export validation mismatch.")
    print(f"Canonical concepts:             {len(canonical):>8}")
    print(f"Semantic parent concepts:       {len(semantic):>8}")
    print(f"Total concept layer nodes:      {len(canonical)+len(semantic):>8}")
    print(f"Execution profiles:             {profile_count:>8}")
    print(f"Explicit evidence requirements: {explicit_evidence_count:>8}")
    print(f"Rules:                          {len(rules):>8}")
    print(f"Applicability clauses:          {len(clauses):>8}")
    print(f"Satisfying evidence:            {len(satisfying):>8}")
    print(f"External bindings:              {len(bindings):>8}")
    print(f"RDF triples:                    {len(g):>8}")
    print(f"GraphML nodes:                  {nxg.number_of_nodes():>8}")
    print(f"GraphML edges:                  {nxg.number_of_edges():>8}")
    print("")
    for p in [
        ttl, owl, graphml,
        out / "evicore_ontology_full_metadata.json",
        out / "evicore_graph_full_validation_report.json",
    ]:
        print(p)

    conn.close()
    if failed:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
