#!/usr/bin/env python3
"""
eviCore obstetrical guideline extraction and reference-data load.

Change history:
- 2026-08-24, version 1.6.5: Corrected recovery duplicate collapsing so inventory IDs are provenance merged into an identical clinical rule rather than participating in the duplicate key. Added regression coverage for duplicate candidates with different inventory IDs.
- 2026-08-24, version 1.6.4: Added deterministic evidence-page relocation inside
  the same guideline section for LLM page-boundary drift, parent-supported short
  evidence spans for PDF tables whose columns split timing/frequency/test text,
  and a CPT-anchored dense-table matcher for heavily interleaved rows. Added
  semantic de-duplication of identical care-rule candidates produced by recursive
  recovery while unioning their inventory IDs/evidence spans. Page provenance is
  corrected only when source text verifies the move; corrections are retained as
  non-blocking normalization warnings.
- 2026-08-24, version 1.6.3: Made source-evidence verification table-aware and
  page-scoped so valid Test/When/Frequency/Codes rows are not rejected merely
  because PDF column layout changes token order. Added literal-week sanitization
  so model-derived values such as 0 for <14, 29 for >28, 27 after week 26, or
  decimalized 13+6 are cleared rather than promoted as source facts. Added
  stronger prompt rules against inferred week arithmetic and context-only
  duplicate inventory items, control-character rejection for malformed model
  JSON, and validation-only blocking when any inventory item still fails
  source-evidence verification.
- 2026-08-23, version 1.6.2: Added Azure OpenAI auth preflight/fail-fast and
  made extraction-only validation runs fail when inventory/extraction auth errors or
  completeness gaps exist, preventing false success summaries.
- 2026-08-23, version 1.6.1: Fixed the empty-inventory false-PASS path. An actionable guideline piece can no longer accept an empty recommendation inventory, and structured extraction must explicitly cover every mandatory inventory ID before it is accepted. Added subpiece-aware inventory filtering for recursive fallback and a non-empty completeness gate for actionable selected sections.
- 2026-08-23, version 1.6.0: Added a two-pass recommendation inventory and
  verified-rule completeness gate so explicit guideline recommendations cannot
  silently disappear when the LLM returns a partial table. Added multi-span
  evidence support for recommendations whose indication, CPT coding, timing, or
  frequency are stated in separate source sentences. SQL promotion is blocked
  when the inventory pass fails, an inventory item is unsupported, or an
  inventoried recommendation has no verified care-rule match. Existing rule
  tables are migrated in place with evidence/inventory JSON columns.
- 2026-08-03, version 1.5.0: Added a chunk-specific recovery pass before
  verification and SQL loading. Failed chunks are retried with smaller requests,
  partial output from those chunks is replaced, and duplicate section labels are
  reported with chunk IDs and page ranges so one failed OB-9 chunk cannot be
  confused with another successful OB-9 chunk.
- 2026-08-03, version 1.4.0: De-duplicate snapshot business-key lists before
  loading temporary SQL tables, preventing PRIMARY KEY failures when fallback
  extraction pieces or repeated guideline headings produce the same key. Also
  treat an empty payload after a truncated/invalid response as suspicious and
  force fallback splitting instead of silently accepting zero extracted rows.
- 2026-08-02, version 1.3.0: Added recursive smaller-piece fallback for a
  section that still fails after normal retries, plus a safe --section-id
  extraction-only test option. SQL loading remains full-snapshot only.
- 2026-08-02, version 1.2.0: Added controlled retries and safe repair for
  malformed Azure OpenAI JSON, blocked SQL loading when any extraction piece
  remains unsuccessful, and removed the unsupported pyodbc cursor timeout.
- 2026-08-01, version 1.1.0: Strengthened complete condition extraction and
  added explicit coverage checks for diabetes, obesity, and hypertensive
  disorders. The priority families are completeness checks, not filters, so
  all other conditions and risk factors remain in scope.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import unicodedata
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple


SCRIPT_VERSION = "1.6.5"
DEFAULT_STORAGE_ACCOUNT_URL = None
DEFAULT_LOOKUP_CONTAINER = "lookup"
DEFAULT_GUIDELINE_BLOB = "evicore_guideline.pdf"
DEFAULT_OUTPUT_CONTAINER = "output"
DEFAULT_OUTPUT_PREFIX = "evicore_guideline"
DEFAULT_OPENAI_API_VERSION = "2024-10-21"
DEFAULT_OPENAI_TOKEN_SCOPE = "https://cognitiveservices.azure.com/.default"

LOGGER = logging.getLogger("evicore_pipeline")

POLICY_CODE_RE = re.compile(r"\bOB\.[A-Z]{2}\.\d{4}\.\d+\.[A-Z]\b")
SECTION_ID_RE = re.compile(r"\(OB-(\d+(?:\.\d+){0,3})\)")
CPT_RE = re.compile(r"(?<!\d)(\d{5})(?!\d)")
ICD_RE = re.compile(r"\b[A-TV-Z][0-9][0-9A-Z](?:\.[0-9A-Z]{1,4})?\b", re.I)
SAFE_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# These patterns are used only for post-extraction completeness checks. They do
# not restrict the guideline sections or conditions sent to Azure OpenAI.
PRIORITY_CONDITION_PATTERNS: Dict[str, Sequence[re.Pattern[str]]] = {
    "diabetes": (
        re.compile(r"\bdiabet(?:es|ic)\b", re.I),
        re.compile(r"\b(?:gestational|pregestational|pre[- ]existing)\s+diabetes\b", re.I),
        re.compile(r"\b(?:type\s*[12]|T[12])\s*(?:diabetes|DM)\b", re.I),
        re.compile(r"\b(?:GDM|DM)\b", re.I),
    ),
    "obesity": (
        re.compile(r"\bobes(?:ity|e)\b", re.I),
        re.compile(r"\b(?:morbid|severe|class\s*[123])\s+obesity\b", re.I),
        re.compile(r"\bbody\s+mass\s+index\b", re.I),
        re.compile(r"\bBMI\b", re.I),
    ),
    "hypertension_and_hypertensive_disorders": (
        re.compile(r"\bhypertens(?:ion|ive)\b", re.I),
        re.compile(r"\b(?:chronic|gestational|pre[- ]existing|pregnancy[- ]induced)\s+hypertension\b", re.I),
        re.compile(r"\b(?:HTN|CHTN|GHTN|PIH)\b", re.I),
        re.compile(r"\bpre[- ]?eclampsia\b", re.I),
        re.compile(r"\beclampsia\b", re.I),
        re.compile(r"\bHELLP\b", re.I),
    ),
}

NOISE_PATTERNS = [
    re.compile(r"©\d{4}\s+eviCore", re.I),
    re.compile(r"400 Buckwalter Place", re.I),
    re.compile(r"www\.eviCore\.com", re.I),
    re.compile(r"^\s*Obstetrical Ultrasound Imaging Guidelines\b.*$", re.I),
    re.compile(r"^\s*V\d+\.\d+\.\d{4}\s*$", re.I),
    re.compile(r"^\s*v\d+\.\d+\.\d{4}\s*$"),
    re.compile(r"^\s*\d+\s+of\s+\d+\s*$", re.I),
]

CANONICAL_TESTS: Sequence[Tuple[str, str]] = (
    ("detailed first-trimester", "Detailed first-trimester obstetric ultrasound"),
    ("detailed first trimester", "Detailed first-trimester obstetric ultrasound"),
    ("nuchal translucency", "Fetal nuchal translucency ultrasound"),
    ("detailed fetal anatomic", "Detailed fetal anatomic scan"),
    ("fetal anatomic scan", "Fetal anatomic scan"),
    ("anatomy scan", "Fetal anatomic scan"),
    ("fetal echocardiography", "Fetal echocardiography"),
    ("fetal echocardiogram", "Fetal echocardiography"),
    ("fetal echo", "Fetal echocardiography"),
    ("middle cerebral artery doppler", "Middle cerebral artery Doppler"),
    ("mca doppler", "Middle cerebral artery Doppler"),
    ("umbilical artery doppler", "Umbilical artery Doppler"),
    ("ua doppler", "Umbilical artery Doppler"),
    ("biophysical profile", "Biophysical profile"),
    ("modified bpp", "Biophysical profile"),
    ("bpp", "Biophysical profile"),
    ("growth ultrasound", "Growth ultrasound"),
    ("growth scan", "Growth ultrasound"),
    ("fetal growth", "Growth ultrasound"),
    ("cervical length", "Cervical length ultrasound"),
    ("transvaginal", "Transvaginal ultrasound"),
    ("limited ultrasound", "Limited obstetrical ultrasound"),
    ("limited or quick look", "Limited obstetrical ultrasound"),
    ("dating ultrasound", "Dating ultrasound"),
    ("dating", "Dating ultrasound"),
    ("fetal mri", "Fetal MRI"),
    ("duplex scan", "Duplex scan"),
    ("3-d rendering", "3D or 4D rendering"),
    ("3d rendering", "3D or 4D rendering"),
    ("4-d rendering", "3D or 4D rendering"),
    ("4d rendering", "3D or 4D rendering"),
    ("amniotic fluid index", "Amniotic fluid assessment"),
    ("afi assessment", "Amniotic fluid assessment"),
)

SYSTEM_INSTRUCTIONS = """
You are reading one section (or one part of a section) of an obstetrical imaging
clinical guideline. Your job is faithful transcription into a fixed JSON
structure. You are not making a clinical decision and you must not add outside
knowledge.

Return one JSON object with two arrays named "conditions" and "care_rules".

For conditions, return:
- condition_name: the disease, pregnancy complication, fetal condition,
  exposure, prior-history risk, demographic risk, or other explicit trigger.
- condition_category: a short category copied or plainly derived from the
  section, such as maternal condition, fetal condition, infection, exposure,
  prior pregnancy risk, or demographic risk.
- definition_or_trigger: the exact threshold or criterion stated in the text.
- diagnosis_codes: an array of objects with "system" and "code". Include only
  diagnosis codes explicitly printed in the text. Never infer an ICD code.
- source_quote: exact contiguous wording from the supplied text.
- source_page: the page number shown in the nearest [[PAGE n]] marker.

For care_rules, return:
- inventory_item_ids: array containing the recommendation inventory ID or IDs
  represented by this rule. Every supplied inventory item must be represented.
- condition_name: the explicit condition that triggers the recommendation.
- test_name: the imaging test or surveillance activity.
- cpt_codes: every five-digit CPT code explicitly tied to that activity.
- start_week and end_week: numbers only when the source states them. A range may
  use start_week/end_week; a one-time start may use start_week with end_week null.
- timing_text: the original timing wording.
- frequency: the original frequency wording.
- qualifier: any condition such as "if FGR is diagnosed" or "if not already
  performed" that changes when the activity applies.
- source_quote: the primary exact contiguous recommendation wording.
- source_page: page number for the primary recommendation span.
- evidence_spans: an array of zero or more objects. Each object contains
  "evidence_type" (recommendation, coding, timing, frequency, qualifier, or
  context), "source_quote" (exact contiguous source wording), and "source_page".
  Use multiple spans when the indication/recommendation and its CPT/timing are
  stated in separate sentences or nearby table cells. Do not invent a span.

Rules:
1. Capture every explicitly named condition or risk factor, not only the main
   section title. This is an all-condition extraction.
2. Give special completeness attention to every explicitly stated form of
   diabetes, obesity/BMI, and hypertension/hypertensive disorders. These are
   completeness checks, not an allowlist.
3. Preserve distinctions stated by the source. Separate rows when subtype,
   threshold, activity, timing, frequency, qualifier, or schedule differs.
4. TABLE DISCIPLINE: read every row of every Test/When/Frequency/Codes table.
   One activity plus one schedule becomes one care-rule row. Do not summarize a
   table into only the first row or the most important row.
5. RECOMMENDATION INVENTORY: use the supplied inventory as a mandatory checklist.
   Return at least one verified-looking care_rule for every inventory_item_id.
   If two inventory entries truly describe one single shared source rule, one
   care_rule may carry both IDs; otherwise do not merge them.
6. Copy CPT digits and gestational week numbers exactly. Do not create a code,
   week, frequency, diagnosis, subtype, or threshold not printed in the source.
   IMPORTANT NUMERIC RULES:
   - For "<14 weeks", use start_week null and end_week 14. Never invent 0.
   - For ">28 weeks", preserve the printed boundary number 28; never convert it
     to 29. Keep the strict comparison in timing_text.
   - For "12 to 13+6 weeks", use start_week 12 and end_week 13; never convert
     13+6 days into a decimal such as 13.86.
   - For "weekly from 18 through 26 weeks and then every other week until 30",
     a second schedule may use end_week 30 with start_week null unless the source
     explicitly prints a new starting week. Never invent week 27.
7. If a CPT/timing/frequency is tied to the recommendation through a separate
   nearby sentence/table cell, put that exact wording in evidence_spans rather
   than dropping the value or fabricating one long quote.
8. If a field is not stated, use an empty string, empty array, or null.
9. source_quote and every evidence_spans.source_quote must be exact source text,
   not a paraphrase.
10. Before returning JSON, compare care_rules against the supplied inventory and
    make sure no inventory_item_id is missing.
11. Do not return explanatory prose, markdown, or code fences.
""".strip()


INVENTORY_SYSTEM_INSTRUCTIONS = """
You are performing a completeness inventory of one section (or one part of a
section) of an obstetrical imaging guideline. Do not make clinical decisions and
do not add outside knowledge.

Return exactly one JSON object with one array named "recommendations".

Inventory every explicit actionable imaging/surveillance recommendation. This is
not a summary. Read bullet lists and every row of every Test/When/Frequency/Codes
table line by line. If a disease subtype has three table rows, return three
recommendations. If the next subtype has five rows, return five recommendations.
Do not stop after the first row.

For each recommendation return:
- condition_name
- test_name
- cpt_codes: every explicitly tied five-digit CPT code
- start_week and end_week: numbers only when explicitly stated
- timing_text
- frequency
- qualifier
- source_quote: primary exact contiguous recommendation wording
- source_page
- evidence_spans: array of exact contiguous source spans with evidence_type,
  source_quote, and source_page. Use multiple spans when coding/timing/context is
  stated separately from the indication.

Important:
1. Inventory only recommendations supported by the supplied text.
2. Preserve disease/subtype distinctions.
3. Do not collapse multiple activities or schedules into one item.
4. Include conditional recommendations such as "if FGR diagnosed" with the
   condition in qualifier.
   Do NOT create a second inventory item for a sentence that only clarifies,
   qualifies, or adds authorization context to an already-inventoried activity
   without defining a different schedule. Attach that sentence as qualifier or
   evidence_spans on the existing recommendation.
5. NUMERIC BOUNDARIES MUST BE LITERAL:
   - "<14 weeks" -> start_week null, end_week 14, never 0.
   - ">28 weeks" -> start_week 28 with timing_text preserving ">28", never 29.
   - "12 to 13+6 weeks" -> start_week 12, end_week 13, never 13.86.
   - "then every other week until 30 weeks" -> do not invent start_week 27.
6. For cross-references alone (for example "See OB-9") do not invent the target
   section's rule here. Inventory only what this supplied text actually states.
7. Copy CPT digits, weeks, timing, frequency, and quotes exactly.
8. Do not return conditions-only mentions, background facts, references, or
   explanatory prose unless they contain an actionable imaging recommendation.
9. Do not return markdown or code fences.
""".strip()


@dataclass
class GuidelineChunk:
    chunk_id: str
    section_id: str
    policy_code: str
    title: str
    page_start: int
    page_end: int
    text: str


@dataclass
class ConditionRecord:
    condition_key: str
    condition_name: str
    condition_category: str
    definition_or_trigger: str
    diagnosis_codes: List[Dict[str, str]]
    section_id: str
    policy_code: str
    source_page: int
    source_quote: str
    guideline_version: str
    source_blob_path: str
    content_hash: str = ""


@dataclass
class CareActivity:
    activity_key: str
    test_name: str
    canonical_test_name: str
    test_name_recognised: bool
    cpt_codes: List[str]
    content_hash: str = ""


@dataclass
class ConditionCareRule:
    rule_key: str
    condition_key: str
    activity_key: str
    condition_name: str
    test_name: str
    cpt_codes: List[str]
    start_week: Optional[float]
    end_week: Optional[float]
    timing_text: str
    frequency: str
    qualifier: str
    section_id: str
    policy_code: str
    source_page: int
    source_quote: str
    guideline_version: str
    source_blob_path: str
    inventory_item_ids: List[str] = field(default_factory=list)
    evidence_spans: List[Dict[str, Any]] = field(default_factory=list)
    content_hash: str = ""


@dataclass
class ReviewItem:
    item_type: str
    section_id: str
    policy_code: str
    flags: List[str]
    record: Dict[str, Any]


@dataclass
class PipelineSummary:
    run_id: str
    script_version: str
    status: str
    started_at_utc: str
    completed_at_utc: Optional[str]
    storage_account_url: str
    lookup_container: str
    guideline_blob: str
    source_blob_path: str
    source_etag: Optional[str]
    source_last_modified_utc: Optional[str]
    source_size_bytes: Optional[int]
    source_sha256: str
    guideline_version: str
    guideline_effective_date: str
    output_container: str
    output_prefix: str
    work_directory: str
    page_count: int = 0
    chunk_count: int = 0
    extracted_condition_count: int = 0
    extracted_rule_count: int = 0
    verified_condition_count: int = 0
    verified_rule_count: int = 0
    review_count: int = 0
    activity_count: int = 0
    raw_inventory_item_count: int = 0
    inventory_item_count: int = 0
    rejected_inventory_item_count: int = 0
    rejected_rule_count: int = 0
    normalization_warning_count: int = 0
    completeness_gap_count: int = 0
    inventory_unmatched_rule_count: int = 0
    missing_section_count: int = 0
    sql_loaded: bool = False
    error_message: Optional[str] = None
    uploaded_blobs: List[str] = field(default_factory=list)


def configure_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def sql_utc_now() -> datetime:
    return utc_now().replace(tzinfo=None)


def tidy_text(value: Any) -> str:
    if value is None:
        return ""
    text = unicodedata.normalize("NFKC", str(value)).replace("\xa0", " ")
    text = text.replace("\u00ad", "")
    return " ".join(text.strip().split())


def normalise_for_match(value: Any) -> str:
    text = tidy_text(value).lower()
    text = text.replace("cpt®", "cpt").replace("cpt ", "cpt ")
    text = re.sub(r"[•▪◦]", " ", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def normalise_cpt_list(codes: Iterable[Any]) -> List[str]:
    cleaned: List[str] = []
    for code in codes or []:
        match = CPT_RE.search(str(code))
        if match:
            cleaned.append(match.group(1))
    return sorted(set(cleaned))




def normalise_evidence_spans(
    raw_spans: Any,
    fallback_quote: str = "",
    fallback_page: int = 0,
) -> List[Dict[str, Any]]:
    """Return unique normalized evidence spans while preserving exact source wording."""
    spans: List[Dict[str, Any]] = []
    seen: set[Tuple[str, int, str]] = set()
    if isinstance(raw_spans, list):
        candidates = raw_spans
    else:
        candidates = []
    for raw in candidates:
        if not isinstance(raw, dict):
            continue
        evidence_type = tidy_text(raw.get("evidence_type") or raw.get("type") or "context")
        quote = tidy_text(raw.get("source_quote") or raw.get("quote"))
        page = int(number_or_none(raw.get("source_page") or raw.get("page")) or 0)
        if not quote:
            continue
        key = (evidence_type.lower(), page, normalise_for_match(quote))
        if key in seen:
            continue
        seen.add(key)
        spans.append(
            {
                "evidence_type": evidence_type or "context",
                "source_quote": quote,
                "source_page": page,
            }
        )

    fallback_quote = tidy_text(fallback_quote)
    if fallback_quote:
        fallback_key = ("recommendation", int(fallback_page or 0), normalise_for_match(fallback_quote))
        if fallback_key not in seen:
            spans.insert(
                0,
                {
                    "evidence_type": "recommendation",
                    "source_quote": fallback_quote,
                    "source_page": int(fallback_page or 0),
                },
            )
    return spans


def evidence_text(source_quote: str, evidence_spans: Sequence[Dict[str, Any]]) -> str:
    values = [tidy_text(source_quote)]
    values.extend(tidy_text(item.get("source_quote")) for item in evidence_spans)
    return " ".join(value for value in values if value)


def normalise_inventory_ids(value: Any) -> List[str]:
    if isinstance(value, str):
        values = [value]
    elif isinstance(value, list):
        values = value
    else:
        values = []
    cleaned = [tidy_text(item) for item in values if tidy_text(item)]
    return list(dict.fromkeys(cleaned))


def text_has_actionable_recommendation_signal(text: str) -> bool:
    """Return True when source text strongly suggests at least one actionable imaging rule.

    This is deliberately conservative and is used only as a completeness guardrail.
    It does not create clinical rules or infer CPT/week values.
    """
    raw = str(text or "")
    lowered = re.sub(r"\s+", " ", raw).lower()
    if not lowered.strip():
        return False

    # Strongest signal: a Test / When / Frequency / Codes table or equivalent.
    if all(token in lowered for token in ("test", "when", "frequency", "codes")):
        return True

    # Narrative recommendations normally contain a CPT plus action/timing language.
    if "cpt" in lowered:
        action_terms = (
            "can be performed", "may be performed", "is indicated", "report",
            "starting at", "starting in", "at ≥", "at >=", "weeks", "weekly",
            "every ", "once", "follow-up", "follow up", "ultrasound",
            "biophysical profile", "bpp", "fetal echo", "fetal echocardi",
            "anatomic scan", "anatomy scan", "doppler", "mri",
        )
        if any(term in lowered for term in action_terms):
            return True
    return False


def inventory_items_for_text(
    inventory_items: Sequence[Dict[str, Any]],
    piece_text: str,
) -> List[Dict[str, Any]]:
    """Keep inventory items whose evidence is actually present in one fallback subpiece."""
    selected: List[Dict[str, Any]] = []
    for item in inventory_items:
        quotes = [tidy_text(item.get("source_quote"))]
        quotes.extend(
            tidy_text(span.get("source_quote"))
            for span in item.get("evidence_spans", [])
            if isinstance(span, dict)
        )
        quotes = [quote for quote in quotes if quote]
        if not quotes:
            continue
        if any(quote_is_in_chunk(quote, piece_text) for quote in quotes):
            selected.append(item)
    return selected


def missing_inventory_ids_from_payload(
    payload: Dict[str, Any],
    inventory_items: Sequence[Dict[str, Any]],
) -> List[str]:
    """Return mandatory inventory IDs not explicitly represented by returned care rules."""
    required = {
        tidy_text(item.get("inventory_item_id"))
        for item in inventory_items
        if tidy_text(item.get("inventory_item_id"))
    }
    if not required:
        return []
    represented: set[str] = set()
    rules = payload.get("care_rules", [])
    if isinstance(rules, list):
        for rule in rules:
            if isinstance(rule, dict):
                represented.update(normalise_inventory_ids(rule.get("inventory_item_ids")))
    return sorted(required - represented)


def inventory_item_key(item: Dict[str, Any]) -> str:
    return stable_hash(
        tidy_text(item.get("chunk_id")),
        tidy_text(item.get("condition_name")).lower(),
        tidy_text(item.get("test_name")).lower(),
        normalise_cpt_list(item.get("cpt_codes", [])),
        number_or_none(item.get("start_week")),
        number_or_none(item.get("end_week")),
        tidy_text(item.get("timing_text")).lower(),
        tidy_text(item.get("frequency")).lower(),
        tidy_text(item.get("qualifier")).lower(),
        normalise_for_match(item.get("source_quote")),
    )


def assign_inventory_ids(
    raw_items: Sequence[Dict[str, Any]],
    chunk: GuidelineChunk,
    piece_number: int,
) -> List[Dict[str, Any]]:
    """Attach deterministic inventory IDs and remove overlap duplicates."""
    output: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        item["chunk_id"] = chunk.chunk_id
        item["section_id"] = chunk.section_id
        item["policy_code"] = chunk.policy_code
        item["piece_number"] = piece_number
        item["cpt_codes"] = normalise_cpt_list(item.get("cpt_codes", []))
        item["source_page"] = int(number_or_none(item.get("source_page")) or chunk.page_start or 0)
        item["evidence_spans"] = normalise_evidence_spans(
            item.get("evidence_spans"),
            tidy_text(item.get("source_quote")),
            item["source_page"],
        )
        item_id = "INV_" + inventory_item_key(item)[:20]
        item["inventory_item_id"] = item_id
        if item_id in seen:
            continue
        seen.add(item_id)
        output.append(item)
    return output

def normalise_diagnosis_codes(codes: Any) -> List[Dict[str, str]]:
    if not isinstance(codes, list):
        return []
    cleaned: List[Dict[str, str]] = []
    seen: set[Tuple[str, str]] = set()
    for item in codes:
        if not isinstance(item, dict):
            continue
        system = tidy_text(item.get("system"))
        code = tidy_text(item.get("code")).upper()
        if not code:
            continue
        pair = (system.upper(), code)
        if pair not in seen:
            cleaned.append({"system": system, "code": code})
            seen.add(pair)
    return cleaned


def number_or_none(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def stable_hash(*parts: Any) -> str:
    payload = "||".join(
        json.dumps(part, ensure_ascii=False, sort_keys=True, default=str)
        if isinstance(part, (dict, list, tuple))
        else tidy_text(part)
        for part in parts
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )


def write_jsonl(path: Path, rows: Iterable[Any]) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            payload = asdict(row) if hasattr(row, "__dataclass_fields__") else row
            handle.write(json.dumps(payload, ensure_ascii=False, default=str) + "\n")
            count += 1
    return count


def read_jsonl(path: Path) -> Iterator[Dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield json.loads(line)


def require_identifier(value: str, label: str) -> str:
    if not SAFE_IDENTIFIER_RE.fullmatch(value):
        raise ValueError(f"{label} must contain only letters, numbers, and underscores.")
    return value


def require_value(value: Optional[str], label: str) -> str:
    cleaned = tidy_text(value)
    if not cleaned:
        raise ValueError(f"{label} is required.")
    return cleaned


def build_default_credential(managed_identity_client_id: Optional[str]) -> Any:
    try:
        from azure.identity import DefaultAzureCredential
    except ImportError as exc:
        raise RuntimeError(
            "azure-identity is required. Install it with: pip install azure-identity"
        ) from exc

    kwargs: Dict[str, Any] = {}
    if managed_identity_client_id:
        kwargs["managed_identity_client_id"] = managed_identity_client_id
    return DefaultAzureCredential(**kwargs)


def build_blob_service_client(storage_account_url: str, credential: Any) -> Any:
    try:
        from azure.storage.blob import BlobServiceClient
    except ImportError as exc:
        raise RuntimeError(
            "azure-storage-blob is required. Install it with: "
            "pip install azure-storage-blob"
        ) from exc
    return BlobServiceClient(account_url=storage_account_url, credential=credential)


def get_secret(key_vault_url: str, secret_name: str, credential: Any) -> str:
    try:
        from azure.keyvault.secrets import SecretClient
    except ImportError as exc:
        raise RuntimeError(
            "azure-keyvault-secrets is required. Install it with: "
            "pip install azure-keyvault-secrets"
        ) from exc

    client = SecretClient(vault_url=key_vault_url, credential=credential)
    secret = client.get_secret(secret_name)
    value = tidy_text(secret.value)
    if not value:
        raise RuntimeError(f"Key Vault secret '{secret_name}' is empty.")
    return value


def download_guideline(
    blob_service: Any,
    container_name: str,
    blob_name: str,
    destination: Path,
) -> Dict[str, Any]:
    destination.parent.mkdir(parents=True, exist_ok=True)
    blob_client = blob_service.get_blob_client(container=container_name, blob=blob_name)
    properties = blob_client.get_blob_properties()
    with destination.open("wb") as handle:
        stream = blob_client.download_blob(max_concurrency=4)
        stream.readinto(handle)

    return {
        "etag": str(getattr(properties, "etag", "") or "").strip('"') or None,
        "last_modified": getattr(properties, "last_modified", None),
        "size": int(getattr(properties, "size", 0) or 0),
    }


def upload_file(
    blob_service: Any,
    container_name: str,
    blob_name: str,
    local_path: Path,
) -> str:
    blob_client = blob_service.get_blob_client(container=container_name, blob=blob_name)
    with local_path.open("rb") as handle:
        blob_client.upload_blob(handle, overwrite=True, max_concurrency=4)
    return f"{container_name}/{blob_name}"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def is_noise(line: str) -> bool:
    return any(pattern.search(line) for pattern in NOISE_PATTERNS)


def clean_page_text(raw: str) -> str:
    kept: List[str] = []
    for line in raw.splitlines():
        if not is_noise(line):
            kept.append(line.rstrip())
    text = "\n".join(kept)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract_pdf_pages(pdf_path: Path) -> List[Dict[str, Any]]:
    try:
        import pdfplumber
    except ImportError as exc:
        raise RuntimeError(
            "pdfplumber is required. Install it with: pip install pdfplumber"
        ) from exc

    pages: List[Dict[str, Any]] = []
    with pdfplumber.open(str(pdf_path)) as pdf:
        for page_number, page in enumerate(pdf.pages, start=1):
            raw = page.extract_text(layout=True) or ""
            pages.append({"page": page_number, "text": clean_page_text(raw)})
    return pages


def document_metadata(pages: Sequence[Dict[str, Any]]) -> Tuple[str, str]:
    text = "\n".join(page["text"] for page in pages[:5])
    version_match = re.search(r"Version\s+([0-9.]+)", text, re.I)
    effective_match = re.search(
        r"Effective\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})", text, re.I
    )
    version = version_match.group(1) if version_match else ""
    effective_date = effective_match.group(1) if effective_match else ""
    return version, effective_date


def find_heading(page_text: str) -> Optional[Dict[str, str]]:
    policy_match = POLICY_CODE_RE.search(page_text)
    section_match = SECTION_ID_RE.search(page_text)
    if not policy_match or not section_match:
        return None

    section_id = "OB-" + section_match.group(1)
    policy_code = policy_match.group(0)
    heading_text = page_text[: section_match.start()]
    title_lines = [line.strip() for line in heading_text.splitlines() if line.strip()]
    title = " ".join(title_lines[-4:]) if title_lines else section_id
    title = re.sub(r"\s+", " ", title).strip(" -")
    return {
        "section_id": section_id,
        "policy_code": policy_code,
        "title": title,
    }


def chunk_identifier(section_id: str, policy_code: str, page_start: int) -> str:
    return "CH_" + stable_hash(section_id, policy_code, page_start)[:16]


def build_chunks(pages: Sequence[Dict[str, Any]]) -> List[GuidelineChunk]:
    chunks: List[GuidelineChunk] = []
    current: Optional[GuidelineChunk] = None

    for page in pages:
        heading = find_heading(page["text"])
        page_text = f"[[PAGE {page['page']}]]\n{page['text']}"
        if heading:
            if current is not None:
                chunks.append(current)
            current = GuidelineChunk(
                chunk_id=chunk_identifier(
                    heading["section_id"], heading["policy_code"], page["page"]
                ),
                section_id=heading["section_id"],
                policy_code=heading["policy_code"],
                title=heading["title"],
                page_start=page["page"],
                page_end=page["page"],
                text=page_text,
            )
        elif current is not None:
            current.text += "\n\n" + page_text
            current.page_end = page["page"]

    if current is not None:
        chunks.append(current)
    return chunks


def split_long_text(text: str, max_chars: int, overlap_chars: int) -> List[str]:
    if len(text) <= max_chars:
        return [text]

    page_blocks = re.split(r"(?=\[\[PAGE \d+\]\])", text)
    page_blocks = [block for block in page_blocks if block.strip()]
    pieces: List[str] = []
    current = ""

    for block in page_blocks:
        if len(block) > max_chars:
            if current:
                pieces.append(current)
                current = ""
            start = 0
            while start < len(block):
                end = min(start + max_chars, len(block))
                pieces.append(block[start:end])
                if end == len(block):
                    break
                start = max(0, end - overlap_chars)
            continue

        candidate = block if not current else current + "\n\n" + block
        if len(candidate) <= max_chars:
            current = candidate
        else:
            pieces.append(current)
            overlap = current[-overlap_chars:] if overlap_chars else ""
            current = (overlap + "\n\n" + block).strip()

    if current:
        pieces.append(current)
    return pieces


def build_openai_client(args: argparse.Namespace, credential: Any) -> Any:
    try:
        from openai import AzureOpenAI
    except ImportError as exc:
        raise RuntimeError("openai is required. Install it with: pip install openai") from exc

    endpoint = require_value(args.openai_endpoint, "--openai-endpoint")
    common = {
        "azure_endpoint": endpoint,
        "api_version": args.openai_api_version,
        "max_retries": args.openai_max_retries,
        "timeout": args.openai_timeout_seconds,
    }

    if args.openai_auth == "managed-identity":
        try:
            from azure.identity import get_bearer_token_provider
        except ImportError as exc:
            raise RuntimeError("azure-identity is required for managed identity.") from exc
        token_provider = get_bearer_token_provider(
            credential,
            args.openai_token_scope,
        )
        return AzureOpenAI(
            azure_ad_token_provider=token_provider,
            **common,
        )

    key_vault_url = require_value(args.key_vault_url, "--key-vault-url")
    secret_name = require_value(args.openai_key_secret, "--openai-key-secret")
    api_key = get_secret(key_vault_url, secret_name, credential)
    return AzureOpenAI(api_key=api_key, **common)



def preflight_openai_access(
    client: Any,
    deployment: str,
    auth_mode: str,
) -> None:
    """Fail fast if the configured Azure OpenAI deployment is not callable.

    This intentionally makes one tiny chat request before guideline extraction so
    authentication/RBAC problems do not generate repeated per-section failures and
    a misleading validation summary. No guideline or patient content is sent.
    """
    LOGGER.info("Azure OpenAI auth mode: %s", auth_mode)
    try:
        response = client.chat.completions.create(
            model=deployment,
            temperature=0.0,
            max_tokens=2,
            messages=[
                {"role": "system", "content": "Connectivity check."},
                {"role": "user", "content": "Reply OK."},
            ],
        )
        if not getattr(response, "choices", None):
            raise RuntimeError("Azure OpenAI preflight returned no choices.")
        LOGGER.info("Azure OpenAI preflight succeeded for deployment %s.", deployment)
    except Exception as exc:
        status_code = getattr(exc, "status_code", None)
        message = str(exc)
        if status_code in (401, 403) or "401" in message or "PermissionDenied" in message:
            if auth_mode == "managed-identity":
                raise RuntimeError(
                    "Azure OpenAI preflight failed with 401/403 while using managed identity. "
                    "The current identity does not have permission on the Azure OpenAI resource. "
                    "Assign the Cognitive Services OpenAI User role (or equivalent approved RBAC) "
                    "to this identity, or rerun explicitly with --openai-auth api-key and the "
                    "Key Vault API-key secret."
                ) from exc
            raise RuntimeError(
                "Azure OpenAI preflight failed with 401/403 while using API-key authentication. "
                "Verify the Azure OpenAI endpoint, deployment, Key Vault secret name/value, and "
                "that the key belongs to this Azure OpenAI resource."
            ) from exc
        raise RuntimeError(
            f"Azure OpenAI preflight failed before extraction: {message}"
        ) from exc

def call_openai_for_inventory_piece(
    client: Any,
    deployment: str,
    chunk: GuidelineChunk,
    piece_number: int,
    piece_count: int,
    piece_text: str,
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
) -> Dict[str, Any]:
    user_text = (
        f"Section: {chunk.section_id}\n"
        f"Policy code: {chunk.policy_code}\n"
        f"Section title: {chunk.title}\n"
        f"Part: {piece_number} of {piece_count}\n\n"
        "Guideline text:\n"
        f"{piece_text}\n\n"
        "Inventory every explicit imaging/surveillance recommendation now."
    )
    request: Dict[str, Any] = {
        "model": deployment,
        "temperature": temperature,
        "max_tokens": max_output_tokens,
        "messages": [
            {"role": "system", "content": INVENTORY_SYSTEM_INSTRUCTIONS},
            {"role": "user", "content": user_text},
        ],
    }
    if use_json_mode:
        request["response_format"] = {"type": "json_object"}
    response = client.chat.completions.create(**request)
    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        raise ValueError(
            "Azure OpenAI inventory response was truncated because the output-token limit was reached."
        )
    return parse_openai_json(choice.message.content or "{}")


def call_openai_for_piece(
    client: Any,
    deployment: str,
    chunk: GuidelineChunk,
    piece_number: int,
    piece_count: int,
    piece_text: str,
    inventory_items: Sequence[Dict[str, Any]],
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
) -> Dict[str, Any]:
    inventory_json = json.dumps(
        [
            {
                "inventory_item_id": item.get("inventory_item_id"),
                "condition_name": item.get("condition_name"),
                "test_name": item.get("test_name"),
                "cpt_codes": item.get("cpt_codes", []),
                "start_week": item.get("start_week"),
                "end_week": item.get("end_week"),
                "timing_text": item.get("timing_text", ""),
                "frequency": item.get("frequency", ""),
                "qualifier": item.get("qualifier", ""),
                "source_quote": item.get("source_quote", ""),
                "source_page": item.get("source_page"),
                "evidence_spans": item.get("evidence_spans", []),
            }
            for item in inventory_items
        ],
        ensure_ascii=False,
    )
    user_text = (
        f"Section: {chunk.section_id}\n"
        f"Policy code: {chunk.policy_code}\n"
        f"Section title: {chunk.title}\n"
        f"Part: {piece_number} of {piece_count}\n\n"
        "Guideline text:\n"
        f"{piece_text}\n\n"
        "Mandatory recommendation inventory for this same text:\n"
        f"{inventory_json}\n\n"
        "Return conditions and care_rules. Reconcile every inventory_item_id before returning JSON."
    )

    request: Dict[str, Any] = {
        "model": deployment,
        "temperature": temperature,
        "max_tokens": max_output_tokens,
        "messages": [
            {"role": "system", "content": SYSTEM_INSTRUCTIONS},
            {"role": "user", "content": user_text},
        ],
    }
    if use_json_mode:
        request["response_format"] = {"type": "json_object"}

    response = client.chat.completions.create(**request)
    choice = response.choices[0]
    if getattr(choice, "finish_reason", None) == "length":
        raise ValueError(
            "Azure OpenAI response was truncated because the output-token limit was reached."
        )
    content = choice.message.content or "{}"
    return parse_openai_json(content)

def parse_openai_json(content: str) -> Dict[str, Any]:
    """Parse one Azure OpenAI response and safely repair malformed Unicode escapes."""
    text = (content or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text)

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        if "Invalid \\uXXXX escape" not in str(exc):
            raise

        repaired = re.sub(r"\\u(?![0-9A-Fa-f]{4})", r"\\\\u", text)
        if repaired == text:
            raise
        payload = json.loads(repaired)
        LOGGER.warning(
            "Repaired an invalid Unicode escape in an Azure OpenAI JSON response."
        )

    if not isinstance(payload, dict):
        raise ValueError("Azure OpenAI returned JSON that was not an object.")

    def has_unexpected_control(value: Any) -> bool:
        if isinstance(value, str):
            return bool(re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", value))
        if isinstance(value, list):
            return any(has_unexpected_control(item) for item in value)
        if isinstance(value, dict):
            return any(has_unexpected_control(item) for item in value.values())
        return False

    if has_unexpected_control(payload):
        raise ValueError(
            "Azure OpenAI JSON contained unexpected control characters; retrying "
            "instead of accepting corrupted comparison/timing text."
        )
    return payload


def merge_extraction_payloads(payloads: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Combine conditions and care rules returned from smaller fallback pieces."""
    merged_conditions: List[Dict[str, Any]] = []
    merged_rules: List[Dict[str, Any]] = []
    for payload in payloads:
        conditions = payload.get("conditions", [])
        rules = payload.get("care_rules", [])
        if isinstance(conditions, list):
            merged_conditions.extend(item for item in conditions if isinstance(item, dict))
        if isinstance(rules, list):
            merged_rules.extend(item for item in rules if isinstance(item, dict))
    return {"conditions": merged_conditions, "care_rules": merged_rules}



def merge_inventory_payloads(payloads: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    merged: List[Dict[str, Any]] = []
    for payload in payloads:
        values = payload.get("recommendations", [])
        if isinstance(values, list):
            merged.extend(item for item in values if isinstance(item, dict))
    return {"recommendations": merged}


def inventory_piece_with_fallback(
    client: Any,
    deployment: str,
    chunk: GuidelineChunk,
    piece_number: int,
    piece_count: int,
    piece_text: str,
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
    request_delay_seconds: float,
    fallback_depth: int = 0,
    max_fallback_depth: int = 3,
    min_fallback_chars: int = 1200,
) -> Dict[str, Any]:
    last_error: Optional[Exception] = None
    had_retryable_failure = False
    for attempt in range(1, 4):
        try:
            payload = call_openai_for_inventory_piece(
                client=client,
                deployment=deployment,
                chunk=chunk,
                piece_number=piece_number,
                piece_count=piece_count,
                piece_text=piece_text,
                use_json_mode=use_json_mode,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
            )
            if "recommendations" not in payload or not isinstance(payload.get("recommendations"), list):
                raise RuntimeError(
                    "Azure OpenAI inventory response did not contain a valid recommendations array."
                )
            recommendations = payload.get("recommendations", [])
            if not recommendations and text_has_actionable_recommendation_signal(piece_text):
                raise RuntimeError(
                    "Azure OpenAI returned an empty recommendation inventory for source text "
                    "that contains actionable imaging/coding signals. Fallback splitting is required."
                )
            if had_retryable_failure and not recommendations:
                raise RuntimeError(
                    "Azure OpenAI returned an empty recommendation inventory after a prior "
                    "truncated or invalid response. Fallback splitting is required."
                )
            if request_delay_seconds > 0:
                time.sleep(request_delay_seconds)
            return payload
        except Exception as exc:
            last_error = exc
            had_retryable_failure = True
            if getattr(exc, "status_code", None) in (401, 403):
                raise RuntimeError(
                    "Azure OpenAI authentication or authorization failed during inventory pass."
                ) from exc
            if attempt < 3:
                LOGGER.warning(
                    "Inventory attempt %s of 3 failed for %s, part %s of %s at depth %s: %s",
                    attempt, chunk.section_id, piece_number, piece_count, fallback_depth, exc,
                )
                time.sleep(2 * attempt)

    if fallback_depth < max_fallback_depth and len(piece_text) > min_fallback_chars:
        subpieces = split_problem_piece(piece_text)
        if len(subpieces) > 1 and all(subpieces):
            payloads: List[Dict[str, Any]] = []
            for sub_index, subpiece in enumerate(subpieces, start=1):
                payloads.append(
                    inventory_piece_with_fallback(
                        client=client,
                        deployment=deployment,
                        chunk=chunk,
                        piece_number=sub_index,
                        piece_count=len(subpieces),
                        piece_text=subpiece,
                        use_json_mode=use_json_mode,
                        max_output_tokens=max_output_tokens,
                        temperature=temperature,
                        request_delay_seconds=request_delay_seconds,
                        fallback_depth=fallback_depth + 1,
                        max_fallback_depth=max_fallback_depth,
                        min_fallback_chars=min_fallback_chars,
                    )
                )
            return merge_inventory_payloads(payloads)

    raise RuntimeError(
        f"Recommendation inventory failed after retries/fallback for {chunk.section_id}, "
        f"part {piece_number} of {piece_count}. Last error: {last_error}"
    ) from last_error


def split_problem_piece(text: str, overlap_chars: int = 600) -> List[str]:
    """Split a stubborn extraction piece near a paragraph or line boundary."""
    if len(text) < 2:
        return [text]

    midpoint = len(text) // 2
    search_radius = min(2500, midpoint)
    left_bound = max(1, midpoint - search_radius)
    right_bound = min(len(text) - 1, midpoint + search_radius)
    window = text[left_bound:right_bound]

    candidates: List[int] = []
    for marker in ("\n\n", "\n", ". "):
        position = window.rfind(marker, 0, midpoint - left_bound)
        if position >= 0:
            candidates.append(left_bound + position + len(marker))
        position = window.find(marker, midpoint - left_bound)
        if position >= 0:
            candidates.append(left_bound + position + len(marker))

    split_at = min(candidates, key=lambda value: abs(value - midpoint)) if candidates else midpoint
    overlap = min(max(overlap_chars, 0), 1000, split_at, len(text) - split_at)
    left = text[: min(len(text), split_at + overlap)].strip()
    right = text[max(0, split_at - overlap) :].strip()

    if not left or not right or left == text or right == text:
        return [text[:midpoint].strip(), text[midpoint:].strip()]
    return [left, right]


def extract_piece_with_fallback(
    client: Any,
    deployment: str,
    chunk: GuidelineChunk,
    piece_number: int,
    piece_count: int,
    piece_text: str,
    inventory_items: Sequence[Dict[str, Any]],
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
    request_delay_seconds: float,
    fallback_depth: int = 0,
    max_fallback_depth: int = 3,
    min_fallback_chars: int = 1200,
) -> Dict[str, Any]:
    """Retry one piece, then recursively split it if the response remains invalid."""
    last_error: Optional[Exception] = None
    had_retryable_failure = False

    for attempt in range(1, 4):
        try:
            payload = call_openai_for_piece(
                client=client,
                deployment=deployment,
                chunk=chunk,
                piece_number=piece_number,
                piece_count=piece_count,
                piece_text=piece_text,
                inventory_items=inventory_items,
                use_json_mode=use_json_mode,
                max_output_tokens=max_output_tokens,
                temperature=temperature,
            )
            if "conditions" not in payload or not isinstance(payload.get("conditions"), list):
                raise RuntimeError(
                    "Azure OpenAI extraction response did not contain a valid conditions array."
                )
            if "care_rules" not in payload or not isinstance(payload.get("care_rules"), list):
                raise RuntimeError(
                    "Azure OpenAI extraction response did not contain a valid care_rules array."
                )
            conditions = payload.get("conditions", [])
            care_rules = payload.get("care_rules", [])
            empty_payload = not conditions and not care_rules
            if inventory_items and not care_rules:
                raise RuntimeError(
                    "Azure OpenAI returned no care rules even though the recommendation inventory "
                    "contains mandatory items."
                )
            missing_ids = missing_inventory_ids_from_payload(payload, inventory_items)
            if missing_ids:
                raise RuntimeError(
                    "Azure OpenAI structured extraction omitted mandatory recommendation inventory "
                    "IDs: " + ", ".join(missing_ids[:20])
                )
            if had_retryable_failure and empty_payload:
                raise RuntimeError(
                    "Azure OpenAI returned an empty extraction payload after a prior "
                    "truncated or invalid response. Fallback splitting is required."
                )
            if request_delay_seconds > 0:
                time.sleep(request_delay_seconds)
            return payload
        except Exception as exc:
            last_error = exc
            had_retryable_failure = True
            if getattr(exc, "status_code", None) in (401, 403):
                raise RuntimeError(
                    "Azure OpenAI authentication or authorization failed. "
                    "Verify the endpoint, deployment, API key, or RBAC role."
                ) from exc

            if attempt < 3:
                LOGGER.warning(
                    "Extraction attempt %s of 3 failed for %s, part %s of %s "
                    "at fallback depth %s: %s",
                    attempt,
                    chunk.section_id,
                    piece_number,
                    piece_count,
                    fallback_depth,
                    exc,
                )
                time.sleep(2 * attempt)

    if fallback_depth < max_fallback_depth and len(piece_text) > min_fallback_chars:
        subpieces = split_problem_piece(piece_text)
        if len(subpieces) > 1 and all(subpiece for subpiece in subpieces):
            LOGGER.warning(
                "Normal retries failed for %s, part %s of %s. "
                "Splitting %s characters into %s smaller fallback pieces at depth %s.",
                chunk.section_id,
                piece_number,
                piece_count,
                len(piece_text),
                len(subpieces),
                fallback_depth + 1,
            )
            payloads: List[Dict[str, Any]] = []
            for sub_index, subpiece in enumerate(subpieces, start=1):
                sub_inventory = inventory_items_for_text(inventory_items, subpiece)
                payloads.append(
                    extract_piece_with_fallback(
                        client=client,
                        deployment=deployment,
                        chunk=chunk,
                        piece_number=sub_index,
                        piece_count=len(subpieces),
                        piece_text=subpiece,
                        inventory_items=sub_inventory,
                        use_json_mode=use_json_mode,
                        max_output_tokens=max_output_tokens,
                        temperature=temperature,
                        request_delay_seconds=request_delay_seconds,
                        fallback_depth=fallback_depth + 1,
                        max_fallback_depth=max_fallback_depth,
                        min_fallback_chars=min_fallback_chars,
                    )
                )
            return merge_extraction_payloads(payloads)

    raise RuntimeError(
        f"Extraction failed after retries and fallback splitting for {chunk.section_id}, "
        f"part {piece_number} of {piece_count}. Last error: {last_error}"
    ) from last_error


def extract_guideline(
    client: Any,
    deployment: str,
    chunks: Sequence[GuidelineChunk],
    max_chars_per_request: int,
    overlap_chars: int,
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
    request_delay_seconds: float,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[ReviewItem]]:
    inventory: List[Dict[str, Any]] = []
    conditions: List[Dict[str, Any]] = []
    care_rules: List[Dict[str, Any]] = []
    reviews: List[ReviewItem] = []
    inventory_seen: set[str] = set()

    for chunk_index, chunk in enumerate(chunks, start=1):
        pieces = split_long_text(chunk.text, max_chars_per_request, overlap_chars)
        chunk_inventory = 0
        chunk_conditions = 0
        chunk_rules = 0

        for piece_index, piece in enumerate(pieces, start=1):
            try:
                inventory_payload = inventory_piece_with_fallback(
                    client=client,
                    deployment=deployment,
                    chunk=chunk,
                    piece_number=piece_index,
                    piece_count=len(pieces),
                    piece_text=piece,
                    use_json_mode=use_json_mode,
                    max_output_tokens=max_output_tokens,
                    temperature=temperature,
                    request_delay_seconds=request_delay_seconds,
                )
                raw_inventory = inventory_payload.get("recommendations", [])
                if not isinstance(raw_inventory, list):
                    raw_inventory = []
                piece_inventory = assign_inventory_ids(raw_inventory, chunk, piece_index)
                unique_piece_inventory: List[Dict[str, Any]] = []
                for item in piece_inventory:
                    item_id = tidy_text(item.get("inventory_item_id"))
                    if not item_id or item_id in inventory_seen:
                        continue
                    inventory_seen.add(item_id)
                    inventory.append(item)
                    unique_piece_inventory.append(item)
                    chunk_inventory += 1
            except Exception as exc:
                LOGGER.error(
                    "Recommendation inventory failed for %s, part %s of %s: %s",
                    chunk.section_id, piece_index, len(pieces), exc,
                )
                reviews.append(
                    ReviewItem(
                        item_type="inventory_error",
                        section_id=chunk.section_id,
                        policy_code=chunk.policy_code,
                        flags=[str(exc)],
                        record={
                            "chunk_id": chunk.chunk_id,
                            "part": piece_index,
                            "part_count": len(pieces),
                        },
                    )
                )
                unique_piece_inventory = []

            try:
                payload = extract_piece_with_fallback(
                    client=client,
                    deployment=deployment,
                    chunk=chunk,
                    piece_number=piece_index,
                    piece_count=len(pieces),
                    piece_text=piece,
                    inventory_items=unique_piece_inventory,
                    use_json_mode=use_json_mode,
                    max_output_tokens=max_output_tokens,
                    temperature=temperature,
                    request_delay_seconds=request_delay_seconds,
                )
            except Exception as exc:
                LOGGER.error(
                    "Extraction failed for %s, part %s of %s after all fallbacks: %s",
                    chunk.section_id, piece_index, len(pieces), exc,
                )
                reviews.append(
                    ReviewItem(
                        item_type="extraction_error",
                        section_id=chunk.section_id,
                        policy_code=chunk.policy_code,
                        flags=[str(exc)],
                        record={
                            "chunk_id": chunk.chunk_id,
                            "part": piece_index,
                            "part_count": len(pieces),
                            "normal_attempts": 3,
                            "fallback_enabled": True,
                        },
                    )
                )
                continue

            raw_conditions = payload.get("conditions", [])
            raw_rules = payload.get("care_rules", [])
            if not isinstance(raw_conditions, list):
                raw_conditions = []
            if not isinstance(raw_rules, list):
                raw_rules = []

            for item in raw_conditions:
                if isinstance(item, dict):
                    item["chunk_id"] = chunk.chunk_id
                    item["section_id"] = chunk.section_id
                    item["policy_code"] = chunk.policy_code
                    item["piece_number"] = piece_index
                    conditions.append(item)
                    chunk_conditions += 1

            for item in raw_rules:
                if isinstance(item, dict):
                    item["chunk_id"] = chunk.chunk_id
                    item["section_id"] = chunk.section_id
                    item["policy_code"] = chunk.policy_code
                    item["piece_number"] = piece_index
                    item["inventory_item_ids"] = normalise_inventory_ids(
                        item.get("inventory_item_ids")
                    )
                    item["evidence_spans"] = normalise_evidence_spans(
                        item.get("evidence_spans"),
                        tidy_text(item.get("source_quote")),
                        int(number_or_none(item.get("source_page")) or chunk.page_start or 0),
                    )
                    care_rules.append(item)
                    chunk_rules += 1

        LOGGER.info(
            "Extracted %s: %s inventory items, %s condition rows and %s care rules (%s/%s).",
            chunk.section_id,
            chunk_inventory,
            chunk_conditions,
            chunk_rules,
            chunk_index,
            len(chunks),
        )

    return inventory, conditions, care_rules, reviews


def recover_failed_extraction_chunks(
    client: Any,
    deployment: str,
    chunks: Sequence[GuidelineChunk],
    raw_inventory: Sequence[Dict[str, Any]],
    raw_conditions: Sequence[Dict[str, Any]],
    raw_rules: Sequence[Dict[str, Any]],
    extraction_reviews: Sequence[ReviewItem],
    max_chars_per_request: int,
    overlap_chars: int,
    use_json_mode: bool,
    max_output_tokens: int,
    temperature: float,
    request_delay_seconds: float,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]], List[ReviewItem]]:
    """Retry chunks with either inventory or extraction failures and replace partial output."""
    blocking_errors = [
        item
        for item in extraction_reviews
        if item.item_type in {"inventory_error", "extraction_error"}
    ]
    if not blocking_errors:
        return (
            list(raw_inventory),
            list(raw_conditions),
            list(raw_rules),
            list(extraction_reviews),
        )

    chunk_by_id = {chunk.chunk_id: chunk for chunk in chunks}
    failed_chunk_ids = list(
        dict.fromkeys(
            tidy_text(item.record.get("chunk_id"))
            for item in blocking_errors
            if tidy_text(item.record.get("chunk_id"))
        )
    )

    recovered_inventory = list(raw_inventory)
    recovered_conditions = list(raw_conditions)
    recovered_rules = list(raw_rules)
    remaining_reviews = [
        item
        for item in extraction_reviews
        if item.item_type not in {"inventory_error", "extraction_error"}
    ]
    recovery_request_size = max(2500, min(max_chars_per_request, 6000))
    recovery_overlap = min(overlap_chars, 300)

    for chunk_id in failed_chunk_ids:
        chunk = chunk_by_id.get(chunk_id)
        original_errors = [
            item for item in blocking_errors
            if tidy_text(item.record.get("chunk_id")) == chunk_id
        ]
        if chunk is None:
            remaining_reviews.extend(original_errors)
            continue

        LOGGER.warning(
            "Recovery pass for failed chunk %s (%s, pages %s-%s). Retrying inventory + extraction with max %s characters.",
            chunk.chunk_id, chunk.section_id, chunk.page_start, chunk.page_end, recovery_request_size,
        )
        recovered_inventory = [item for item in recovered_inventory if tidy_text(item.get("chunk_id")) != chunk_id]
        recovered_conditions = [item for item in recovered_conditions if tidy_text(item.get("chunk_id")) != chunk_id]
        recovered_rules = [item for item in recovered_rules if tidy_text(item.get("chunk_id")) != chunk_id]

        retry_inventory, retry_conditions, retry_rules, retry_reviews = extract_guideline(
            client=client,
            deployment=deployment,
            chunks=[chunk],
            max_chars_per_request=recovery_request_size,
            overlap_chars=recovery_overlap,
            use_json_mode=use_json_mode,
            max_output_tokens=max_output_tokens,
            temperature=temperature,
            request_delay_seconds=request_delay_seconds,
        )
        retry_errors = [
            item for item in retry_reviews
            if item.item_type in {"inventory_error", "extraction_error"}
        ]
        if retry_errors:
            remaining_reviews.extend(retry_reviews)
            LOGGER.error(
                "Recovery pass still failed for chunk %s (%s, pages %s-%s).",
                chunk.chunk_id, chunk.section_id, chunk.page_start, chunk.page_end,
            )
            continue

        recovered_inventory.extend(retry_inventory)
        recovered_conditions.extend(retry_conditions)
        recovered_rules.extend(retry_rules)
        remaining_reviews.extend(retry_reviews)
        LOGGER.info(
            "Recovery succeeded for chunk %s: %s inventory, %s conditions, %s care rules.",
            chunk.chunk_id, len(retry_inventory), len(retry_conditions), len(retry_rules),
        )

    remaining_reviews.extend(
        item for item in blocking_errors if not tidy_text(item.record.get("chunk_id"))
    )
    return recovered_inventory, recovered_conditions, recovered_rules, remaining_reviews


def failed_extraction_details(
    extraction_errors: Sequence[ReviewItem],
    chunk_by_id: Dict[str, GuidelineChunk],
) -> List[str]:
    """Return precise failed chunk details, including duplicate section labels."""
    details: List[str] = []
    for item in extraction_errors:
        chunk_id = tidy_text(item.record.get("chunk_id"))
        chunk = chunk_by_id.get(chunk_id)
        if chunk is None:
            label = item.section_id or "unknown section"
            details.append(f"{label} [chunk {chunk_id or 'unknown'}]")
            continue
        details.append(
            f"{chunk.section_id} [chunk {chunk.chunk_id}, "
            f"pages {chunk.page_start}-{chunk.page_end}]"
        )
    return sorted(set(details))


def page_text_from_chunk(chunk_text: str, page: int) -> str:
    """Return one [[PAGE n]] slice from a guideline chunk.

    A missing page marker returns an empty string rather than the whole chunk.
    Returning the whole chunk can accidentally validate a quote against the wrong
    page and defeats page-level provenance.
    """
    if not chunk_text:
        return ""
    if not page:
        return chunk_text
    pattern = re.compile(
        rf"\[\[PAGE\s+{int(page)}\]\]\s*(.*?)(?=\n\s*\[\[PAGE\s+\d+\]\]|\Z)",
        re.S,
    )
    match = pattern.search(chunk_text)
    return match.group(1).strip() if match else ""


def chunk_page_texts(chunk: GuidelineChunk) -> Dict[int, str]:
    """Return page-number -> exact extracted text for all pages in a chunk."""
    output: Dict[int, str] = {}
    pattern = re.compile(
        r"\[\[PAGE\s+(\d+)\]\]\s*(.*?)(?=\n\s*\[\[PAGE\s+\d+\]\]|\Z)",
        re.S,
    )
    for match in pattern.finditer(chunk.text or ""):
        output[int(match.group(1))] = match.group(2).strip()
    if not output and chunk.page_start:
        output[int(chunk.page_start)] = chunk.text or ""
    return output


def evidence_tokens(value: Any) -> List[str]:
    """Token form used only for tolerant PDF-layout evidence matching."""
    text = normalise_for_match(value)
    return re.findall(r"[a-z]+(?:'[a-z]+)?|\d+(?:\.\d+)?", text)


def _token_set_coverage(quote: str, source_text: str) -> float:
    quote_tokens = set(evidence_tokens(quote))
    source_tokens = set(evidence_tokens(source_text))
    if not quote_tokens:
        return 0.0
    return len(quote_tokens & source_tokens) / len(quote_tokens)


def _has_exact_ngram(quote: str, source_text: str, size: int = 4) -> bool:
    quote_tokens = evidence_tokens(quote)
    source_tokens = evidence_tokens(source_text)
    if len(quote_tokens) < size:
        return False
    source_ngrams = {
        tuple(source_tokens[index:index + size])
        for index in range(max(0, len(source_tokens) - size + 1))
    }
    return any(
        tuple(quote_tokens[index:index + size]) in source_ngrams
        for index in range(len(quote_tokens) - size + 1)
    )


def quote_match_mode(source_quote: str, source_text: str) -> str:
    """Return exact/layout_supported/none for candidate evidence.

    Longer reconstructed table rows may be validated by token coverage plus an
    exact n-gram. Very short snippets remain exact-only here; short timing,
    frequency, qualifier, or test spans are handled by parent-supported evidence
    logic after the primary recommendation itself has been source-verified.
    """
    quote = normalise_for_match(source_quote)
    text = normalise_for_match(source_text)
    if not quote or not text:
        return "none"
    if quote in text:
        return "exact"
    token_count = len(evidence_tokens(source_quote))
    if token_count < 6:
        return "none"
    coverage = _token_set_coverage(source_quote, source_text)
    if coverage >= 0.85 and _has_exact_ngram(source_quote, source_text, size=4):
        return "layout_supported"

    # Dense PDF tables can interleave Test/When/Frequency/Codes columns so
    # strongly that no four-token sequence survives. For a longer candidate, a
    # very high page-token coverage plus a three-token anchor is accepted only
    # when a CPT code in the candidate is also literally present on that page.
    # This remains page-scoped and therefore does not permit cross-section joins.
    quote_cpts = set(CPT_RE.findall(source_quote or ""))
    page_cpts = set(CPT_RE.findall(source_text or ""))
    if (
        coverage >= 0.90
        and quote_cpts
        and quote_cpts.issubset(page_cpts)
        and _has_exact_ngram(source_quote, source_text, size=3)
    ):
        return "layout_supported"
    return "none"


def locate_quote_in_chunk(
    source_quote: str,
    chunk: GuidelineChunk,
    preferred_page: int,
) -> Tuple[str, int]:
    """Locate evidence on the cited page, then deterministically across the section.

    LLMs occasionally cite the next page when a PDF table continues across a page
    boundary. We correct the page only when the quote itself is supported by an
    exact or layout-supported match elsewhere inside the same guideline section.
    """
    quote = tidy_text(source_quote)
    if not quote:
        return "none", int(preferred_page or 0)

    pages = chunk_page_texts(chunk)
    preferred_page = int(preferred_page or 0)
    if preferred_page:
        mode = quote_match_mode(quote, pages.get(preferred_page, ""))
        if mode != "none":
            return mode, preferred_page

    exact_matches: List[int] = []
    layout_matches: List[int] = []
    for page, page_text in pages.items():
        mode = quote_match_mode(quote, page_text)
        if mode == "exact":
            exact_matches.append(page)
        elif mode == "layout_supported":
            layout_matches.append(page)

    candidates = exact_matches or layout_matches
    if not candidates:
        return "none", preferred_page
    if preferred_page:
        page = min(candidates, key=lambda value: (abs(value - preferred_page), value))
    else:
        page = min(candidates)
    return ("exact" if exact_matches else "layout_supported"), page


def span_match_mode(
    span_quote: str,
    span_page: int,
    chunk: GuidelineChunk,
    primary_quote: str,
    primary_mode: str,
    primary_page: int,
) -> Tuple[str, int]:
    """Verify a supporting evidence span without over-rejecting PDF table cells.

    First try page-level evidence, including deterministic page relocation. If a
    short span cannot independently match because PDF columns split its words, it
    may inherit support from an already-verified primary recommendation only when
    every span token is contained in that primary recommendation. This never adds
    a CPT/week/qualifier that is absent from the verified primary evidence.
    """
    quote = tidy_text(span_quote)
    if not quote:
        return "none", int(span_page or primary_page or 0)

    mode, located_page = locate_quote_in_chunk(quote, chunk, int(span_page or primary_page or 0))
    if mode != "none":
        return mode, located_page

    if primary_mode != "none" and tidy_text(primary_quote):
        span_tokens = evidence_tokens(quote)
        if span_tokens and _token_set_coverage(quote, primary_quote) >= 0.999:
            return "parent_supported", int(primary_page or span_page or 0)

    return "none", int(span_page or primary_page or 0)


def quote_is_in_chunk(source_quote: str, chunk_text: str) -> bool:
    return quote_match_mode(source_quote, chunk_text) != "none"


def cpt_is_in_quote(code: str, source_quote: str) -> bool:
    return code in set(CPT_RE.findall(source_quote))


def diagnosis_code_is_in_quote(code: str, source_quote: str) -> bool:
    clean_code = re.sub(r"\s+", "", code.upper())
    clean_quote = re.sub(r"\s+", "", source_quote.upper())
    return clean_code in clean_quote


def week_is_in_quote(week: float, source_quote: str) -> bool:
    numbers = re.findall(r"(?<!\d)\d+(?:\.\d+)?(?!\d)", source_quote)
    return any(abs(float(value) - float(week)) < 0.001 for value in numbers)


def page_is_valid(page: int, chunk: GuidelineChunk) -> bool:
    return chunk.page_start <= page <= chunk.page_end


def code_supported_by_source_page(
    code: str,
    combined_evidence: str,
    source_page_text: str,
    primary_quote_supported: bool,
) -> bool:
    if cpt_is_in_quote(code, combined_evidence):
        return True
    return (
        primary_quote_supported
        and code in set(CPT_RE.findall(source_page_text or ""))
    )


def source_context_for_token(
    token: str,
    source_page_text: str,
    before_lines: int = 2,
    after_lines: int = 2,
) -> str:
    """Return a small exact page-text neighborhood containing a CPT/token."""
    lines = (source_page_text or "").splitlines()
    for index, line in enumerate(lines):
        if token in line:
            start = max(0, index - before_lines)
            end = min(len(lines), index + after_lines + 1)
            return "\n".join(lines[start:end]).strip()
    return ""


def sanitize_literal_week(
    value: Optional[float],
    combined_evidence: str,
    field_name: str,
    warnings: List[str],
) -> Optional[float]:
    """Remove model-derived week arithmetic instead of promoting it as source fact."""
    if value is None:
        return None
    if week_is_in_quote(value, combined_evidence):
        return value
    warnings.append(
        f"{field_name} {value:g} was not literally printed in the cited evidence and was cleared"
    )
    return None


def canonical_test_name(raw_name: str) -> Tuple[str, bool]:
    cleaned = tidy_text(raw_name)
    lowered = cleaned.lower()
    for phrase, canonical in CANONICAL_TESTS:
        if phrase in lowered:
            return canonical, True
    return cleaned, False



def verify_inventory_items(
    raw_inventory: Sequence[Dict[str, Any]],
    chunk_by_id: Dict[str, GuidelineChunk],
) -> Tuple[List[Dict[str, Any]], List[ReviewItem]]:
    verified: List[Dict[str, Any]] = []
    reviews: List[ReviewItem] = []
    seen: set[str] = set()

    for raw in raw_inventory:
        item = dict(raw)
        chunk = chunk_by_id.get(tidy_text(item.get("chunk_id")))
        flags: List[str] = []
        warnings: List[str] = []
        if chunk is None:
            flags.append("chunk id was not found")
            chunk = GuidelineChunk("", "", "", "", 0, 0, "")

        condition_name = tidy_text(item.get("condition_name"))
        test_name = tidy_text(item.get("test_name"))
        source_quote = tidy_text(item.get("source_quote"))
        source_page = int(number_or_none(item.get("source_page")) or chunk.page_start or 0)
        source_page_text = page_text_from_chunk(chunk.text, source_page)
        spans = normalise_evidence_spans(item.get("evidence_spans"), source_quote, source_page)
        codes = normalise_cpt_list(item.get("cpt_codes", []))
        start_week = number_or_none(item.get("start_week"))
        end_week = number_or_none(item.get("end_week"))

        if not condition_name:
            flags.append("condition name is blank")
        if not test_name:
            flags.append("test name is blank")

        primary_mode = "none"
        original_source_page = source_page
        if not source_quote:
            flags.append("source quote is blank")
        else:
            primary_mode, located_page = locate_quote_in_chunk(source_quote, chunk, source_page)
            if primary_mode == "none":
                flags.append("source quote was not supported by the cited guideline section pages")
            else:
                source_page = located_page
                source_page_text = page_text_from_chunk(chunk.text, source_page)
                if original_source_page and source_page != original_source_page:
                    warnings.append(
                        f"source_page {original_source_page} was corrected to {source_page} from verified source text"
                    )
        if source_page and not page_is_valid(source_page, chunk):
            flags.append("source page is outside the section page range")

        verified_spans: List[Dict[str, Any]] = []
        for span in spans:
            span = dict(span)
            quote = tidy_text(span.get("source_quote"))
            page = int(number_or_none(span.get("source_page")) or source_page or 0)
            original_span_page = page
            mode, page = span_match_mode(
                quote, page, chunk, source_quote, primary_mode, source_page
            ) if quote else ("none", page)
            span["match_mode"] = mode
            span["source_page"] = page
            if original_span_page and page != original_span_page:
                span["source_page_original"] = original_span_page
            if quote and mode == "none":
                flags.append("an evidence span was not supported by the cited guideline section pages")
            if page and not page_is_valid(page, chunk):
                flags.append("an evidence span page is outside the section page range")
            verified_spans.append(span)

        combined = evidence_text(source_quote, verified_spans)
        for code in codes:
            if not code_supported_by_source_page(
                code,
                combined,
                source_page_text,
                primary_mode != "none",
            ):
                flags.append(f"CPT code {code} was not supported by source evidence")
            elif not cpt_is_in_quote(code, combined):
                context = source_context_for_token(code, source_page_text)
                if context:
                    verified_spans.append(
                        {
                            "evidence_type": "coding_context",
                            "source_quote": context,
                            "source_page": source_page,
                            "match_mode": "exact",
                        }
                    )
                    combined = evidence_text(source_quote, verified_spans)

        start_week = sanitize_literal_week(start_week, combined, "start_week", warnings)
        end_week = sanitize_literal_week(end_week, combined, "end_week", warnings)

        item["condition_name"] = condition_name
        item["test_name"] = test_name
        item["cpt_codes"] = codes
        item["start_week"] = start_week
        item["end_week"] = end_week
        item["source_quote"] = source_quote
        item["source_page"] = source_page
        item["source_quote_match_mode"] = primary_mode
        item["evidence_spans"] = verified_spans
        if warnings:
            item["normalization_warnings"] = list(dict.fromkeys(warnings))

        item_id = tidy_text(item.get("inventory_item_id")) or (
            "INV_" + inventory_item_key(item)[:20]
        )
        item["inventory_item_id"] = item_id

        if warnings:
            reviews.append(
                ReviewItem(
                    item_type="normalization_warning",
                    section_id=chunk.section_id,
                    policy_code=chunk.policy_code,
                    flags=list(dict.fromkeys(warnings)),
                    record=dict(item),
                )
            )

        if flags:
            reviews.append(
                ReviewItem(
                    item_type="inventory_item",
                    section_id=chunk.section_id,
                    policy_code=chunk.policy_code,
                    flags=list(dict.fromkeys(flags)),
                    record=item,
                )
            )
            continue

        if item_id in seen:
            continue
        seen.add(item_id)
        verified.append(item)

    return verified, reviews

def rule_matches_inventory_item(rule: ConditionCareRule, item: Dict[str, Any]) -> bool:
    item_id = tidy_text(item.get("inventory_item_id"))
    if item_id and item_id in rule.inventory_item_ids:
        return True
    if rule.section_id != tidy_text(item.get("section_id")):
        return False
    if tidy_text(rule.condition_name).lower() != tidy_text(item.get("condition_name")).lower():
        return False
    item_test, _ = canonical_test_name(tidy_text(item.get("test_name")))
    if tidy_text(rule.test_name).lower() != tidy_text(item_test).lower():
        return False

    item_codes = set(normalise_cpt_list(item.get("cpt_codes", [])))
    rule_codes = set(rule.cpt_codes)
    if item_codes and not item_codes.issubset(rule_codes):
        return False

    item_start = number_or_none(item.get("start_week"))
    item_end = number_or_none(item.get("end_week"))
    if item_start is not None:
        if rule.start_week is None or abs(item_start - rule.start_week) > 0.001:
            return False
    if item_end is not None:
        if rule.end_week is None or abs(item_end - rule.end_week) > 0.001:
            return False

    item_quote = normalise_for_match(item.get("source_quote"))
    rule_evidence = normalise_for_match(evidence_text(rule.source_quote, rule.evidence_spans))
    if item_quote and item_quote in rule_evidence:
        return True

    item_timing = normalise_for_match(item.get("timing_text"))
    item_frequency = normalise_for_match(item.get("frequency"))
    item_qualifier = normalise_for_match(item.get("qualifier"))
    if item_timing and item_timing != normalise_for_match(rule.timing_text):
        return False
    if item_frequency and item_frequency != normalise_for_match(rule.frequency):
        return False
    if item_qualifier and item_qualifier != normalise_for_match(rule.qualifier):
        return False
    return bool(item_timing or item_frequency or item_qualifier or item_codes)


def completeness_reconciliation(
    inventory: Sequence[Dict[str, Any]],
    rules: Sequence[ConditionCareRule],
    expected_nonempty: bool = False,
) -> Tuple[Dict[str, Any], List[ReviewItem]]:
    matched_rule_indexes: set[int] = set()
    gaps: List[Dict[str, Any]] = []
    reviews: List[ReviewItem] = []
    item_results: List[Dict[str, Any]] = []

    if expected_nonempty and not inventory:
        empty_gap = {
            "inventory_item_id": None,
            "section_id": None,
            "policy_code": None,
            "condition_name": None,
            "test_name": None,
            "cpt_codes": [],
            "start_week": None,
            "end_week": None,
            "source_page": None,
            "matched_rule_keys": [],
            "status": "empty_inventory_for_actionable_content",
        }
        gaps.append(empty_gap)
        reviews.append(
            ReviewItem(
                item_type="completeness_gap",
                section_id="",
                policy_code="",
                flags=[
                    "Actionable guideline content was selected but the verified recommendation inventory is empty"
                ],
                record=empty_gap,
            )
        )

    for item in inventory:
        matches = [
            index for index, rule in enumerate(rules)
            if rule_matches_inventory_item(rule, item)
        ]
        matched_rule_indexes.update(matches)
        status = "matched" if matches else "missing_verified_rule"
        result = {
            "inventory_item_id": item.get("inventory_item_id"),
            "section_id": item.get("section_id"),
            "policy_code": item.get("policy_code"),
            "condition_name": item.get("condition_name"),
            "test_name": item.get("test_name"),
            "cpt_codes": item.get("cpt_codes", []),
            "start_week": item.get("start_week"),
            "end_week": item.get("end_week"),
            "source_page": item.get("source_page"),
            "matched_rule_keys": [rules[index].rule_key for index in matches],
            "status": status,
        }
        item_results.append(result)
        if not matches:
            gaps.append(result)
            reviews.append(
                ReviewItem(
                    item_type="completeness_gap",
                    section_id=tidy_text(item.get("section_id")),
                    policy_code=tidy_text(item.get("policy_code")),
                    flags=[
                        "A verified recommendation-inventory item did not produce a verified care rule"
                    ],
                    record=dict(item),
                )
            )

    unmatched_rules = [
        {
            "rule_key": rule.rule_key,
            "section_id": rule.section_id,
            "condition_name": rule.condition_name,
            "test_name": rule.test_name,
            "cpt_codes": rule.cpt_codes,
            "source_page": rule.source_page,
        }
        for index, rule in enumerate(rules)
        if index not in matched_rule_indexes
    ]
    return {
        "inventory_item_count": len(inventory),
        "verified_rule_count": len(rules),
        "matched_inventory_item_count": len(inventory) - len(gaps),
        "completeness_gap_count": len(gaps),
        "unmatched_verified_rule_count": len(unmatched_rules),
        "status": "pass" if not gaps else "review_required",
        "items": item_results,
        "gaps": gaps,
        "unmatched_verified_rules": unmatched_rules,
        "note": (
            "Unmatched verified rules are not automatically errors: the structured extraction pass "
            "can occasionally find a source-supported rule the inventory pass did not enumerate. "
            "Any missing verified rule for an inventory item blocks SQL promotion."
        ),
    }, reviews


def verify_conditions(
    raw_conditions: Sequence[Dict[str, Any]],
    chunk_by_id: Dict[str, GuidelineChunk],
    guideline_version: str,
    source_blob_path: str,
) -> Tuple[List[ConditionRecord], List[ReviewItem]]:
    verified: List[ConditionRecord] = []
    reviews: List[ReviewItem] = []
    seen_content: set[str] = set()

    for raw in raw_conditions:
        chunk = chunk_by_id.get(tidy_text(raw.get("chunk_id")))
        flags: List[str] = []
        if chunk is None:
            flags.append("chunk id was not found")
            chunk = GuidelineChunk("", "", "", "", 0, 0, "")

        condition_name = tidy_text(raw.get("condition_name"))
        condition_category = tidy_text(raw.get("condition_category"))
        definition = tidy_text(raw.get("definition_or_trigger"))
        source_quote = tidy_text(raw.get("source_quote"))
        source_page = int(number_or_none(raw.get("source_page")) or chunk.page_start or 0)
        diagnosis_codes = normalise_diagnosis_codes(raw.get("diagnosis_codes"))

        if not condition_name:
            flags.append("condition name is blank")
        if not source_quote:
            flags.append("source quote is blank")
        else:
            source_page_text = page_text_from_chunk(chunk.text, source_page)
            if quote_match_mode(source_quote, source_page_text) == "none":
                flags.append("source quote was not supported by the cited guideline page")
        if source_page and not page_is_valid(source_page, chunk):
            flags.append("source page is outside the section page range")

        for code_item in diagnosis_codes:
            code = code_item["code"]
            if not diagnosis_code_is_in_quote(code, source_quote):
                flags.append(f"diagnosis code {code} was not found in the source quote")

        if flags:
            reviews.append(
                ReviewItem(
                    item_type="condition",
                    section_id=chunk.section_id,
                    policy_code=chunk.policy_code,
                    flags=flags,
                    record=raw,
                )
            )
            continue

        condition_key = stable_hash(
            condition_name.lower(),
            chunk.section_id,
            chunk.policy_code,
            normalise_for_match(definition),
            normalise_for_match(source_quote),
        )
        content_hash = stable_hash(
            condition_name,
            condition_category,
            definition,
            diagnosis_codes,
            chunk.section_id,
            chunk.policy_code,
            source_page,
            source_quote,
            guideline_version,
        )
        if content_hash in seen_content:
            continue
        seen_content.add(content_hash)

        verified.append(
            ConditionRecord(
                condition_key=condition_key,
                condition_name=condition_name,
                condition_category=condition_category,
                definition_or_trigger=definition,
                diagnosis_codes=diagnosis_codes,
                section_id=chunk.section_id,
                policy_code=chunk.policy_code,
                source_page=source_page,
                source_quote=source_quote,
                guideline_version=guideline_version,
                source_blob_path=source_blob_path,
                content_hash=content_hash,
            )
        )

    return verified, reviews


def raw_rule_semantic_key(raw: Dict[str, Any]) -> str:
    """Stable clinical key used to collapse overlap/fallback duplicate candidates."""
    return stable_hash(
        tidy_text(raw.get("chunk_id")),
        tidy_text(raw.get("condition_name")).lower(),
        tidy_text(raw.get("test_name")).lower(),
        normalise_cpt_list(raw.get("cpt_codes", [])),
        number_or_none(raw.get("start_week")),
        number_or_none(raw.get("end_week")),
        tidy_text(raw.get("timing_text")).lower(),
        tidy_text(raw.get("frequency")).lower(),
        tidy_text(raw.get("qualifier")).lower(),
    )


def merge_raw_rule_duplicates(raw_rules: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse exact clinical duplicates created by overlap/recovery splitting.

    Evidence spans and inventory IDs are unioned so provenance is not discarded.
    Distinct schedules, qualifiers, CPT bundles, or conditions remain separate.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []
    for candidate in raw_rules:
        if not isinstance(candidate, dict):
            continue
        item = dict(candidate)
        key = raw_rule_semantic_key(item)
        if key not in merged:
            item["inventory_item_ids"] = normalise_inventory_ids(item.get("inventory_item_ids"))
            item["evidence_spans"] = normalise_evidence_spans(
                item.get("evidence_spans"),
                tidy_text(item.get("source_quote")),
                int(number_or_none(item.get("source_page")) or 0),
            )
            merged[key] = item
            order.append(key)
            continue

        existing = merged[key]
        existing["inventory_item_ids"] = list(dict.fromkeys(
            normalise_inventory_ids(existing.get("inventory_item_ids"))
            + normalise_inventory_ids(item.get("inventory_item_ids"))
        ))
        spans = list(existing.get("evidence_spans", [])) + list(item.get("evidence_spans", []) or [])
        existing["evidence_spans"] = normalise_evidence_spans(
            spans,
            tidy_text(existing.get("source_quote") or item.get("source_quote")),
            int(number_or_none(existing.get("source_page") or item.get("source_page")) or 0),
        )
    return [merged[key] for key in order]


def verify_care_rules(
    raw_rules: Sequence[Dict[str, Any]],
    chunk_by_id: Dict[str, GuidelineChunk],
    conditions: Sequence[ConditionRecord],
    guideline_version: str,
    source_blob_path: str,
) -> Tuple[List[CareActivity], List[ConditionCareRule], List[ReviewItem]]:
    activities: Dict[str, CareActivity] = {}
    rules: List[ConditionCareRule] = []
    reviews: List[ReviewItem] = []
    seen_rules: set[str] = set()

    condition_index: Dict[Tuple[str, str], ConditionRecord] = {}
    for condition in conditions:
        condition_index.setdefault(
            (condition.section_id, condition.condition_name.lower()),
            condition,
        )

    for raw in raw_rules:
        chunk = chunk_by_id.get(tidy_text(raw.get("chunk_id")))
        flags: List[str] = []
        if chunk is None:
            flags.append("chunk id was not found")
            chunk = GuidelineChunk("", "", "", "", 0, 0, "")

        condition_name = tidy_text(raw.get("condition_name"))
        test_name = tidy_text(raw.get("test_name"))
        codes = normalise_cpt_list(raw.get("cpt_codes", []))
        start_week = number_or_none(raw.get("start_week"))
        end_week = number_or_none(raw.get("end_week"))
        timing_text = tidy_text(raw.get("timing_text"))
        frequency = tidy_text(raw.get("frequency"))
        qualifier = tidy_text(raw.get("qualifier"))
        source_quote = tidy_text(raw.get("source_quote"))
        source_page = int(number_or_none(raw.get("source_page")) or chunk.page_start or 0)
        inventory_item_ids = normalise_inventory_ids(raw.get("inventory_item_ids"))
        evidence_spans = normalise_evidence_spans(
            raw.get("evidence_spans"), source_quote, source_page
        )
        source_page_text = page_text_from_chunk(chunk.text, source_page)
        warnings: List[str] = []

        if not condition_name:
            flags.append("condition name is blank")
        if not test_name:
            flags.append("test name is blank")

        primary_mode = "none"
        original_source_page = source_page
        if not source_quote:
            flags.append("source quote is blank")
        else:
            primary_mode, located_page = locate_quote_in_chunk(source_quote, chunk, source_page)
            if primary_mode == "none":
                flags.append("source quote was not supported by the cited guideline section pages")
            else:
                source_page = located_page
                source_page_text = page_text_from_chunk(chunk.text, source_page)
                if original_source_page and source_page != original_source_page:
                    warnings.append(
                        f"source_page {original_source_page} was corrected to {source_page} from verified source text"
                    )
        if source_page and not page_is_valid(source_page, chunk):
            flags.append("source page is outside the section page range")

        verified_spans: List[Dict[str, Any]] = []
        for span in evidence_spans:
            span = dict(span)
            span_quote = tidy_text(span.get("source_quote"))
            span_page = int(number_or_none(span.get("source_page")) or source_page or 0)
            original_span_page = span_page
            mode, span_page = span_match_mode(
                span_quote, span_page, chunk, source_quote, primary_mode, source_page
            ) if span_quote else ("none", span_page)
            span["match_mode"] = mode
            span["source_page"] = span_page
            if original_span_page and span_page != original_span_page:
                span["source_page_original"] = original_span_page
            if span_quote and mode == "none":
                flags.append("an evidence span was not supported by the cited guideline section pages")
            if span_page and not page_is_valid(span_page, chunk):
                flags.append("an evidence span page is outside the section page range")
            verified_spans.append(span)

        combined_evidence = evidence_text(source_quote, verified_spans)

        for code in codes:
            if not code_supported_by_source_page(
                code,
                combined_evidence,
                source_page_text,
                primary_mode != "none",
            ):
                flags.append(f"CPT code {code} was not supported by source evidence")
            elif not cpt_is_in_quote(code, combined_evidence):
                context = source_context_for_token(code, source_page_text)
                if context:
                    verified_spans.append(
                        {
                            "evidence_type": "coding_context",
                            "source_quote": context,
                            "source_page": source_page,
                            "match_mode": "exact",
                        }
                    )
                    combined_evidence = evidence_text(source_quote, verified_spans)

        start_week = sanitize_literal_week(
            start_week, combined_evidence, "start_week", warnings
        )
        end_week = sanitize_literal_week(
            end_week, combined_evidence, "end_week", warnings
        )
        evidence_spans = verified_spans

        if warnings:
            raw = dict(raw)
            raw["normalization_warnings"] = list(dict.fromkeys(warnings))
            reviews.append(
                ReviewItem(
                    item_type="normalization_warning",
                    section_id=chunk.section_id,
                    policy_code=chunk.policy_code,
                    flags=list(dict.fromkeys(warnings)),
                    record=raw,
                )
            )

        if not codes and not timing_text and not frequency:
            flags.append("care rule has no CPT code, timing, or frequency")

        if flags:
            reviews.append(
                ReviewItem(
                    item_type="care_rule",
                    section_id=chunk.section_id,
                    policy_code=chunk.policy_code,
                    flags=flags,
                    record=raw,
                )
            )
            continue

        matching_condition = condition_index.get((chunk.section_id, condition_name.lower()))
        if matching_condition is None:
            condition_key = stable_hash(
                condition_name.lower(),
                chunk.section_id,
                chunk.policy_code,
                normalise_for_match(source_quote),
            )
        else:
            condition_key = matching_condition.condition_key

        canonical_name, recognised = canonical_test_name(test_name)
        activity_key = stable_hash(canonical_name.lower(), codes)
        activity_content_hash = stable_hash(canonical_name, codes)
        activities.setdefault(
            activity_key,
            CareActivity(
                activity_key=activity_key,
                test_name=test_name,
                canonical_test_name=canonical_name,
                test_name_recognised=recognised,
                cpt_codes=codes,
                content_hash=activity_content_hash,
            ),
        )

        rule_key = stable_hash(
            condition_key,
            activity_key,
            chunk.section_id,
            start_week,
            end_week,
            timing_text.lower(),
            frequency.lower(),
            qualifier.lower(),
            normalise_for_match(source_quote),
        )
        content_hash = stable_hash(
            condition_key,
            activity_key,
            condition_name,
            test_name,
            codes,
            start_week,
            end_week,
            timing_text,
            frequency,
            qualifier,
            chunk.section_id,
            chunk.policy_code,
            source_page,
            source_quote,
            evidence_spans,
            inventory_item_ids,
            guideline_version,
        )
        if content_hash in seen_rules:
            continue
        seen_rules.add(content_hash)

        rules.append(
            ConditionCareRule(
                rule_key=rule_key,
                condition_key=condition_key,
                activity_key=activity_key,
                condition_name=condition_name,
                test_name=canonical_name,
                cpt_codes=codes,
                start_week=start_week,
                end_week=end_week,
                timing_text=timing_text,
                frequency=frequency,
                qualifier=qualifier,
                section_id=chunk.section_id,
                policy_code=chunk.policy_code,
                source_page=source_page,
                source_quote=source_quote,
                guideline_version=guideline_version,
                source_blob_path=source_blob_path,
                inventory_item_ids=inventory_item_ids,
                evidence_spans=evidence_spans,
                content_hash=content_hash,
            )
        )

    return list(activities.values()), rules, reviews


def add_conditions_missing_from_rule_list(
    conditions: List[ConditionRecord],
    rules: Sequence[ConditionCareRule],
) -> None:
    existing = {(item.section_id, item.condition_name.lower()) for item in conditions}
    for rule in rules:
        pair = (rule.section_id, rule.condition_name.lower())
        if pair in existing:
            continue
        content_hash = stable_hash(
            rule.condition_name,
            "",
            "",
            [],
            rule.section_id,
            rule.policy_code,
            rule.source_page,
            rule.source_quote,
            rule.guideline_version,
        )
        conditions.append(
            ConditionRecord(
                condition_key=rule.condition_key,
                condition_name=rule.condition_name,
                condition_category="",
                definition_or_trigger="",
                diagnosis_codes=[],
                section_id=rule.section_id,
                policy_code=rule.policy_code,
                source_page=rule.source_page,
                source_quote=rule.source_quote,
                guideline_version=rule.guideline_version,
                source_blob_path=rule.source_blob_path,
                content_hash=content_hash,
            )
        )
        existing.add(pair)


def coverage_report(
    chunks: Sequence[GuidelineChunk],
    conditions: Sequence[ConditionRecord],
    rules: Sequence[ConditionCareRule],
) -> Dict[str, Any]:
    all_sections = {chunk.section_id for chunk in chunks}
    condition_sections = {item.section_id for item in conditions}
    rule_sections = {item.section_id for item in rules}
    covered_sections = condition_sections | rule_sections
    missing_sections = sorted(all_sections - covered_sections)
    return {
        "sections_in_document": len(all_sections),
        "sections_with_conditions": len(condition_sections),
        "sections_with_care_rules": len(rule_sections),
        "sections_with_any_output": len(covered_sections),
        "missing_sections": missing_sections,
        "note": (
            "Reference-only and coding-only sections may legitimately produce no "
            "condition or care-rule rows. Review every missing section before use."
        ),
    }


def text_matches_priority_family(
    text: Any,
    patterns: Sequence[re.Pattern[str]],
) -> bool:
    value = tidy_text(text)
    return bool(value) and any(pattern.search(value) for pattern in patterns)


def priority_condition_coverage(
    chunks: Sequence[GuidelineChunk],
    conditions: Sequence[ConditionRecord],
    rules: Sequence[ConditionCareRule],
) -> Tuple[Dict[str, Any], List[ReviewItem]]:
    """Compare priority disease-family mentions with verified output by section."""
    chunk_by_section = {chunk.section_id: chunk for chunk in chunks}
    report: Dict[str, Any] = {}
    reviews: List[ReviewItem] = []

    for family_name, patterns in PRIORITY_CONDITION_PATTERNS.items():
        source_sections = {
            chunk.section_id
            for chunk in chunks
            if text_matches_priority_family(chunk.text, patterns)
        }
        condition_sections = {
            condition.section_id
            for condition in conditions
            if text_matches_priority_family(
                " ".join(
                    [
                        condition.condition_name,
                        condition.condition_category,
                        condition.definition_or_trigger,
                        condition.source_quote,
                    ]
                ),
                patterns,
            )
        }
        rule_sections = {
            rule.section_id
            for rule in rules
            if text_matches_priority_family(
                " ".join(
                    [
                        rule.condition_name,
                        rule.timing_text,
                        rule.frequency,
                        rule.qualifier,
                        rule.source_quote,
                    ]
                ),
                patterns,
            )
        }
        output_sections = condition_sections | rule_sections
        missing_output_sections = sorted(source_sections - output_sections)

        report[family_name] = {
            "source_section_count": len(source_sections),
            "source_sections": sorted(source_sections),
            "verified_condition_section_count": len(condition_sections),
            "verified_condition_sections": sorted(condition_sections),
            "verified_care_rule_section_count": len(rule_sections),
            "verified_care_rule_sections": sorted(rule_sections),
            "missing_output_sections": missing_output_sections,
            "status": (
                "not_found_in_source"
                if not source_sections
                else "review_required"
                if missing_output_sections
                else "covered"
            ),
        }

        for section_id in missing_output_sections:
            chunk = chunk_by_section[section_id]
            reviews.append(
                ReviewItem(
                    item_type="priority_condition_coverage",
                    section_id=section_id,
                    policy_code=chunk.policy_code,
                    flags=[
                        f"{family_name} wording appears in the guideline section "
                        "but no verified condition or care-rule row matched it"
                    ],
                    record={
                        "family": family_name,
                        "section_id": section_id,
                        "policy_code": chunk.policy_code,
                        "title": chunk.title,
                        "page_start": chunk.page_start,
                        "page_end": chunk.page_end,
                    },
                )
            )

    return {
        "purpose": (
            "Completeness audit for diabetes, obesity, and hypertensive disorders. "
            "These families do not filter or limit all-condition extraction."
        ),
        "families": report,
    }, reviews


def create_output_files(
    work_dir: Path,
    chunks: Sequence[GuidelineChunk],
    recommendation_inventory: Sequence[Dict[str, Any]],
    raw_conditions: Sequence[Dict[str, Any]],
    raw_rules: Sequence[Dict[str, Any]],
    conditions: Sequence[ConditionRecord],
    activities: Sequence[CareActivity],
    rules: Sequence[ConditionCareRule],
    reviews: Sequence[ReviewItem],
    coverage: Dict[str, Any],
    priority_coverage: Dict[str, Any],
    completeness: Dict[str, Any],
) -> Dict[str, Path]:
    files = {
        "chunks": work_dir / "chunks.jsonl",
        "recommendation_inventory": work_dir / "recommendation_inventory.jsonl",
        "extracted_conditions": work_dir / "extracted_conditions.jsonl",
        "extracted_care_rules": work_dir / "extracted_care_rules.jsonl",
        "verified_conditions": work_dir / "verified_conditions.jsonl",
        "care_activities": work_dir / "care_activities.jsonl",
        "condition_care_rules": work_dir / "condition_care_rules.jsonl",
        "needs_review": work_dir / "needs_review.jsonl",
        "coverage": work_dir / "coverage_summary.json",
        "priority_condition_coverage": work_dir / "priority_condition_coverage.json",
        "completeness_reconciliation": work_dir / "completeness_reconciliation.json",
    }
    write_jsonl(files["chunks"], chunks)
    write_jsonl(files["recommendation_inventory"], recommendation_inventory)
    write_jsonl(files["extracted_conditions"], raw_conditions)
    write_jsonl(files["extracted_care_rules"], raw_rules)
    write_jsonl(files["verified_conditions"], conditions)
    write_jsonl(files["care_activities"], activities)
    write_jsonl(files["condition_care_rules"], rules)
    write_jsonl(files["needs_review"], reviews)
    write_json(files["coverage"], coverage)
    write_json(files["priority_condition_coverage"], priority_coverage)
    write_json(files["completeness_reconciliation"], completeness)
    return files


def database_objects(reference_schema: str, work_schema: str) -> Dict[str, str]:
    reference_schema = require_identifier(reference_schema, "reference schema")
    work_schema = require_identifier(work_schema, "work schema")
    return {
        "condition": f"[{reference_schema}].[evicore_condition]",
        "activity": f"[{reference_schema}].[evicore_care_activity]",
        "rule": f"[{reference_schema}].[evicore_condition_care_rule]",
        "run": f"[{work_schema}].[evicore_guideline_run]",
        "review": f"[{work_schema}].[evicore_guideline_review]",
    }


def create_database_tables(
    cursor: Any,
    reference_schema: str,
    work_schema: str,
) -> None:
    objects = database_objects(reference_schema, work_schema)
    ref = require_identifier(reference_schema, "reference schema")
    work = require_identifier(work_schema, "work schema")

    sql = f"""
IF SCHEMA_ID('{ref}') IS NULL EXEC('CREATE SCHEMA [{ref}]');
IF SCHEMA_ID('{work}') IS NULL EXEC('CREATE SCHEMA [{work}]');

IF OBJECT_ID('{objects['run']}', 'U') IS NULL
BEGIN
    CREATE TABLE {objects['run']} (
        run_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        script_version VARCHAR(30) NOT NULL,
        run_status VARCHAR(30) NOT NULL,
        source_blob_path NVARCHAR(1000) NOT NULL,
        source_sha256 CHAR(64) NOT NULL,
        guideline_version NVARCHAR(50) NULL,
        started_at DATETIME2 NOT NULL,
        completed_at DATETIME2 NULL,
        condition_count INT NULL,
        activity_count INT NULL,
        rule_count INT NULL,
        review_count INT NULL,
        error_message NVARCHAR(MAX) NULL
    );
END;

IF OBJECT_ID('{objects['condition']}', 'U') IS NULL
BEGIN
    CREATE TABLE {objects['condition']} (
        condition_row_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        condition_key CHAR(64) NOT NULL,
        condition_name NVARCHAR(300) NOT NULL,
        condition_category NVARCHAR(200) NULL,
        definition_or_trigger NVARCHAR(MAX) NULL,
        diagnosis_codes_json NVARCHAR(MAX) NULL,
        section_id VARCHAR(30) NOT NULL,
        policy_code VARCHAR(50) NOT NULL,
        source_page INT NULL,
        source_quote NVARCHAR(MAX) NOT NULL,
        guideline_version NVARCHAR(50) NULL,
        source_blob_path NVARCHAR(1000) NOT NULL,
        content_hash CHAR(64) NOT NULL,
        effective_from DATETIME2 NOT NULL,
        effective_to DATETIME2 NULL,
        is_current BIT NOT NULL,
        run_id UNIQUEIDENTIFIER NOT NULL
    );
END;

IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE name = 'UX_evicore_condition_current'
      AND object_id = OBJECT_ID('{objects['condition']}')
)
CREATE UNIQUE INDEX UX_evicore_condition_current
    ON {objects['condition']} (condition_key) WHERE is_current = 1;

IF OBJECT_ID('{objects['activity']}', 'U') IS NULL
BEGIN
    CREATE TABLE {objects['activity']} (
        activity_row_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        activity_key CHAR(64) NOT NULL,
        test_name NVARCHAR(300) NOT NULL,
        canonical_test_name NVARCHAR(300) NOT NULL,
        test_name_recognised BIT NOT NULL,
        cpt_codes_json NVARCHAR(500) NOT NULL,
        content_hash CHAR(64) NOT NULL,
        effective_from DATETIME2 NOT NULL,
        effective_to DATETIME2 NULL,
        is_current BIT NOT NULL,
        run_id UNIQUEIDENTIFIER NOT NULL
    );
END;

IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE name = 'UX_evicore_activity_current'
      AND object_id = OBJECT_ID('{objects['activity']}')
)
CREATE UNIQUE INDEX UX_evicore_activity_current
    ON {objects['activity']} (activity_key) WHERE is_current = 1;

IF OBJECT_ID('{objects['rule']}', 'U') IS NULL
BEGIN
    CREATE TABLE {objects['rule']} (
        rule_row_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        rule_key CHAR(64) NOT NULL,
        condition_key CHAR(64) NOT NULL,
        activity_key CHAR(64) NOT NULL,
        condition_name NVARCHAR(300) NOT NULL,
        test_name NVARCHAR(300) NOT NULL,
        cpt_codes_json NVARCHAR(500) NOT NULL,
        start_week FLOAT NULL,
        end_week FLOAT NULL,
        timing_text NVARCHAR(300) NULL,
        frequency NVARCHAR(300) NULL,
        qualifier NVARCHAR(MAX) NULL,
        section_id VARCHAR(30) NOT NULL,
        policy_code VARCHAR(50) NOT NULL,
        source_page INT NULL,
        source_quote NVARCHAR(MAX) NOT NULL,
        evidence_spans_json NVARCHAR(MAX) NULL,
        inventory_item_ids_json NVARCHAR(MAX) NULL,
        guideline_version NVARCHAR(50) NULL,
        source_blob_path NVARCHAR(1000) NOT NULL,
        content_hash CHAR(64) NOT NULL,
        effective_from DATETIME2 NOT NULL,
        effective_to DATETIME2 NULL,
        is_current BIT NOT NULL,
        run_id UNIQUEIDENTIFIER NOT NULL
    );
END;

IF COL_LENGTH('{ref}.evicore_condition_care_rule', 'evidence_spans_json') IS NULL
    ALTER TABLE {objects['rule']} ADD evidence_spans_json NVARCHAR(MAX) NULL;
IF COL_LENGTH('{ref}.evicore_condition_care_rule', 'inventory_item_ids_json') IS NULL
    ALTER TABLE {objects['rule']} ADD inventory_item_ids_json NVARCHAR(MAX) NULL;

IF NOT EXISTS (
    SELECT 1 FROM sys.indexes
    WHERE name = 'UX_evicore_rule_current'
      AND object_id = OBJECT_ID('{objects['rule']}')
)
CREATE UNIQUE INDEX UX_evicore_rule_current
    ON {objects['rule']} (rule_key) WHERE is_current = 1;

IF OBJECT_ID('{objects['review']}', 'U') IS NULL
BEGIN
    CREATE TABLE {objects['review']} (
        review_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        run_id UNIQUEIDENTIFIER NOT NULL,
        item_type VARCHAR(50) NOT NULL,
        section_id VARCHAR(30) NULL,
        policy_code VARCHAR(50) NULL,
        flags_json NVARCHAR(MAX) NOT NULL,
        record_json NVARCHAR(MAX) NOT NULL,
        created_at DATETIME2 NOT NULL
    );
END;
"""
    cursor.execute(sql)


def upsert_condition(
    cursor: Any,
    table_name: str,
    condition: ConditionRecord,
    run_id: str,
    now: datetime,
) -> str:
    cursor.execute(
        f"SELECT content_hash FROM {table_name} "
        "WHERE condition_key = ? AND is_current = 1",
        condition.condition_key,
    )
    current = cursor.fetchone()
    if current is not None and current[0] == condition.content_hash:
        return "unchanged"
    if current is not None:
        cursor.execute(
            f"UPDATE {table_name} SET is_current = 0, effective_to = ? "
            "WHERE condition_key = ? AND is_current = 1",
            now,
            condition.condition_key,
        )

    cursor.execute(
        f"INSERT INTO {table_name} ("
        "condition_key, condition_name, condition_category, definition_or_trigger, "
        "diagnosis_codes_json, section_id, policy_code, source_page, source_quote, "
        "guideline_version, source_blob_path, content_hash, effective_from, "
        "effective_to, is_current, run_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, ?)",
        condition.condition_key,
        condition.condition_name,
        condition.condition_category,
        condition.definition_or_trigger,
        json.dumps(condition.diagnosis_codes, ensure_ascii=False),
        condition.section_id,
        condition.policy_code,
        condition.source_page,
        condition.source_quote,
        condition.guideline_version,
        condition.source_blob_path,
        condition.content_hash,
        now,
        run_id,
    )
    return "inserted" if current is None else "versioned"


def upsert_activity(
    cursor: Any,
    table_name: str,
    activity: CareActivity,
    run_id: str,
    now: datetime,
) -> str:
    cursor.execute(
        f"SELECT content_hash FROM {table_name} "
        "WHERE activity_key = ? AND is_current = 1",
        activity.activity_key,
    )
    current = cursor.fetchone()
    if current is not None and current[0] == activity.content_hash:
        return "unchanged"
    if current is not None:
        cursor.execute(
            f"UPDATE {table_name} SET is_current = 0, effective_to = ? "
            "WHERE activity_key = ? AND is_current = 1",
            now,
            activity.activity_key,
        )

    cursor.execute(
        f"INSERT INTO {table_name} ("
        "activity_key, test_name, canonical_test_name, test_name_recognised, "
        "cpt_codes_json, content_hash, effective_from, effective_to, is_current, run_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, NULL, 1, ?)",
        activity.activity_key,
        activity.test_name,
        activity.canonical_test_name,
        1 if activity.test_name_recognised else 0,
        json.dumps(activity.cpt_codes),
        activity.content_hash,
        now,
        run_id,
    )
    return "inserted" if current is None else "versioned"


def upsert_rule(
    cursor: Any,
    table_name: str,
    rule: ConditionCareRule,
    run_id: str,
    now: datetime,
) -> str:
    cursor.execute(
        f"SELECT content_hash FROM {table_name} "
        "WHERE rule_key = ? AND is_current = 1",
        rule.rule_key,
    )
    current = cursor.fetchone()
    if current is not None and current[0] == rule.content_hash:
        return "unchanged"
    if current is not None:
        cursor.execute(
            f"UPDATE {table_name} SET is_current = 0, effective_to = ? "
            "WHERE rule_key = ? AND is_current = 1",
            now,
            rule.rule_key,
        )

    cursor.execute(
        f"INSERT INTO {table_name} ("
        "rule_key, condition_key, activity_key, condition_name, test_name, "
        "cpt_codes_json, start_week, end_week, timing_text, frequency, qualifier, "
        "section_id, policy_code, source_page, source_quote, evidence_spans_json, "
        "inventory_item_ids_json, guideline_version, source_blob_path, content_hash, "
        "effective_from, effective_to, is_current, run_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, 1, ?)",
        rule.rule_key,
        rule.condition_key,
        rule.activity_key,
        rule.condition_name,
        rule.test_name,
        json.dumps(rule.cpt_codes),
        rule.start_week,
        rule.end_week,
        rule.timing_text,
        rule.frequency,
        rule.qualifier,
        rule.section_id,
        rule.policy_code,
        rule.source_page,
        rule.source_quote,
        json.dumps(rule.evidence_spans, ensure_ascii=False),
        json.dumps(rule.inventory_item_ids, ensure_ascii=False),
        rule.guideline_version,
        rule.source_blob_path,
        rule.content_hash,
        now,
        run_id,
    )
    return "inserted" if current is None else "versioned"


def unique_business_keys(
    seen_keys: Sequence[str],
    key_column: str,
    table_name: str,
) -> List[str]:
    """Return nonblank business keys once, preserving their original order."""
    unique_keys = list(dict.fromkeys(key for key in seen_keys if key))
    duplicate_count = len(seen_keys) - len(unique_keys)
    if duplicate_count:
        LOGGER.warning(
            "Removed %s duplicate %s value(s) before snapshot closure for %s.",
            duplicate_count,
            key_column,
            table_name,
        )
    return unique_keys


def close_missing_snapshot_rows(
    cursor: Any,
    table_name: str,
    key_column: str,
    source_blob_path: str,
    seen_keys: Sequence[str],
    now: datetime,
) -> int:
    temp_name = "#seen_" + uuid.uuid4().hex[:10]
    cursor.execute(f"CREATE TABLE {temp_name} (business_key CHAR(64) PRIMARY KEY)")
    unique_keys = unique_business_keys(seen_keys, key_column, table_name)
    if unique_keys:
        cursor.fast_executemany = True
        cursor.executemany(
            f"INSERT INTO {temp_name} (business_key) VALUES (?)",
            [(key,) for key in unique_keys],
        )
    cursor.execute(
        f"UPDATE target SET is_current = 0, effective_to = ? "
        f"FROM {table_name} AS target "
        f"WHERE target.source_blob_path = ? AND target.is_current = 1 "
        f"AND NOT EXISTS (SELECT 1 FROM {temp_name} AS seen "
        f"WHERE seen.business_key = target.{key_column})",
        now,
        source_blob_path,
    )
    count = int(cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0)
    cursor.execute(f"DROP TABLE {temp_name}")
    return count


def close_missing_global_rows(
    cursor: Any,
    table_name: str,
    key_column: str,
    seen_keys: Sequence[str],
    now: datetime,
) -> int:
    """Close current rows that are not part of the latest complete snapshot."""
    temp_name = "#seen_" + uuid.uuid4().hex[:10]
    cursor.execute(f"CREATE TABLE {temp_name} (business_key CHAR(64) PRIMARY KEY)")
    unique_keys = unique_business_keys(seen_keys, key_column, table_name)
    if unique_keys:
        cursor.fast_executemany = True
        cursor.executemany(
            f"INSERT INTO {temp_name} (business_key) VALUES (?)",
            [(key,) for key in unique_keys],
        )
    cursor.execute(
        f"UPDATE target SET is_current = 0, effective_to = ? "
        f"FROM {table_name} AS target "
        f"WHERE target.is_current = 1 "
        f"AND NOT EXISTS (SELECT 1 FROM {temp_name} AS seen "
        f"WHERE seen.business_key = target.{key_column})",
        now,
    )
    count = int(cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0)
    cursor.execute(f"DROP TABLE {temp_name}")
    return count


def load_to_azure_sql(
    connection_string: str,
    reference_schema: str,
    work_schema: str,
    run_id: str,
    source_blob_path: str,
    source_sha256: str,
    guideline_version: str,
    started_at: datetime,
    conditions: Sequence[ConditionRecord],
    activities: Sequence[CareActivity],
    rules: Sequence[ConditionCareRule],
    reviews: Sequence[ReviewItem],
    query_timeout_seconds: int,
    expected_database: str,
) -> Dict[str, Any]:
    try:
        import pyodbc
    except ImportError as exc:
        raise RuntimeError("pyodbc is required. Install it with: pip install pyodbc") from exc

    objects = database_objects(reference_schema, work_schema)
    counts = {
        "condition_inserted": 0,
        "condition_versioned": 0,
        "condition_unchanged": 0,
        "activity_inserted": 0,
        "activity_versioned": 0,
        "activity_unchanged": 0,
        "activity_closed_missing": 0,
        "rule_inserted": 0,
        "rule_versioned": 0,
        "rule_unchanged": 0,
        "condition_closed_missing": 0,
        "rule_closed_missing": 0,
    }

    connection = pyodbc.connect(connection_string, autocommit=False)
    connection.timeout = query_timeout_seconds
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT DB_NAME()")
        actual_database = str(cursor.fetchone()[0])
        if actual_database.casefold() != expected_database.casefold():
            raise RuntimeError(f"Connected to database {actual_database!r}; expected {expected_database!r}. SQL load aborted before writes.")
        create_database_tables(cursor, reference_schema, work_schema)
        connection.commit()

        cursor.execute(
            f"INSERT INTO {objects['run']} ("
            "run_id, script_version, run_status, source_blob_path, source_sha256, "
            "guideline_version, started_at) VALUES (?, ?, 'running', ?, ?, ?, ?)",
            run_id,
            SCRIPT_VERSION,
            source_blob_path,
            source_sha256,
            guideline_version,
            started_at.replace(tzinfo=None),
        )
        connection.commit()

        now = sql_utc_now()
        try:
            for condition in conditions:
                result = upsert_condition(cursor, objects["condition"], condition, run_id, now)
                counts[f"condition_{result}"] += 1

            for activity in activities:
                result = upsert_activity(cursor, objects["activity"], activity, run_id, now)
                counts[f"activity_{result}"] += 1

            for rule in rules:
                result = upsert_rule(cursor, objects["rule"], rule, run_id, now)
                counts[f"rule_{result}"] += 1

            counts["activity_closed_missing"] = close_missing_global_rows(
                cursor,
                objects["activity"],
                "activity_key",
                [row.activity_key for row in activities],
                now,
            )
            counts["condition_closed_missing"] = close_missing_snapshot_rows(
                cursor,
                objects["condition"],
                "condition_key",
                source_blob_path,
                [row.condition_key for row in conditions],
                now,
            )
            counts["rule_closed_missing"] = close_missing_snapshot_rows(
                cursor,
                objects["rule"],
                "rule_key",
                source_blob_path,
                [row.rule_key for row in rules],
                now,
            )

            for review in reviews:
                cursor.execute(
                    f"INSERT INTO {objects['review']} ("
                    "run_id, item_type, section_id, policy_code, flags_json, "
                    "record_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    run_id,
                    review.item_type,
                    review.section_id,
                    review.policy_code,
                    json.dumps(review.flags, ensure_ascii=False),
                    json.dumps(review.record, ensure_ascii=False, default=str),
                    now,
                )

            completed = sql_utc_now()
            cursor.execute(
                f"UPDATE {objects['run']} SET run_status = 'success', completed_at = ?, "
                "condition_count = ?, activity_count = ?, rule_count = ?, review_count = ? "
                "WHERE run_id = ?",
                completed,
                len(conditions),
                len(activities),
                len(rules),
                len(reviews),
                run_id,
            )
            connection.commit()
        except Exception as exc:
            connection.rollback()
            cursor.execute(
                f"UPDATE {objects['run']} SET run_status = 'failed', completed_at = ?, "
                "error_message = ? WHERE run_id = ?",
                sql_utc_now(),
                str(exc)[:8000],
                run_id,
            )
            connection.commit()
            raise
    finally:
        connection.close()

    return counts


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Read the eviCore obstetrical guideline from Azure Blob Storage, "
            "extract and verify condition-based imaging rules, and optionally "
            "load the verified reference data into Azure SQL."
        )
    )

    storage = parser.add_argument_group("Azure Blob Storage")
    storage.add_argument(
        "--storage-account-url",
        default=os.getenv("STORAGE_ACCOUNT_URL", DEFAULT_STORAGE_ACCOUNT_URL),
        help="HTTPS Azure Blob account URL. Set STORAGE_ACCOUNT_URL or pass this argument.",
    )
    storage.add_argument(
        "--lookup-container",
        default=os.getenv("EVICORE_LOOKUP_CONTAINER", DEFAULT_LOOKUP_CONTAINER),
        help="Container holding the guideline PDF.",
    )
    storage.add_argument(
        "--guideline-blob",
        default=os.getenv("EVICORE_GUIDELINE_BLOB", DEFAULT_GUIDELINE_BLOB),
        help="Blob name or folder path of the guideline PDF.",
    )
    storage.add_argument(
        "--output-container",
        default=os.getenv("EVICORE_OUTPUT_CONTAINER", DEFAULT_OUTPUT_CONTAINER),
        help="Container used for run outputs.",
    )
    storage.add_argument(
        "--output-prefix",
        default=os.getenv("EVICORE_OUTPUT_PREFIX", DEFAULT_OUTPUT_PREFIX),
        help="Folder prefix for dated output files.",
    )
    storage.add_argument(
        "--skip-output-upload",
        action="store_true",
        help="Keep outputs local and do not upload them to Blob Storage.",
    )

    identity = parser.add_argument_group("Identity and Key Vault")
    identity.add_argument(
        "--managed-identity-client-id",
        default=os.getenv("AZURE_CLIENT_ID"),
        help="Optional client ID for a user-assigned managed identity.",
    )
    identity.add_argument(
        "--key-vault-url",
        default=os.getenv("KEYVAULT_URL"),
        help="Key Vault URL. Required for API-key authentication or SQL load.",
    )

    openai_group = parser.add_argument_group("Azure OpenAI")
    openai_group.add_argument(
        "--openai-endpoint",
        default=os.getenv("AZURE_OPENAI_ENDPOINT"),
        help="Azure OpenAI resource endpoint.",
    )
    openai_group.add_argument(
        "--openai-deployment",
        default=os.getenv("AZURE_OPENAI_DEPLOYMENT"),
        help="Azure OpenAI chat deployment name.",
    )
    openai_group.add_argument(
        "--openai-api-version",
        default=os.getenv("AZURE_OPENAI_API_VERSION", DEFAULT_OPENAI_API_VERSION),
    )
    openai_group.add_argument(
        "--openai-auth",
        choices=("managed-identity", "api-key"),
        default=os.getenv("AZURE_OPENAI_AUTH", "managed-identity"),
        help="Managed identity is preferred. API keys are read from Key Vault.",
    )
    openai_group.add_argument(
        "--openai-key-secret",
        default=os.getenv("AZURE_OPENAI_KEY_SECRET"),
        help="Key Vault secret name containing the Azure OpenAI API key.",
    )
    openai_group.add_argument(
        "--openai-token-scope",
        default=os.getenv("AZURE_OPENAI_TOKEN_SCOPE", DEFAULT_OPENAI_TOKEN_SCOPE),
    )
    openai_group.add_argument("--openai-max-retries", type=int, default=5)
    openai_group.add_argument("--openai-timeout-seconds", type=float, default=180.0)
    openai_group.add_argument("--openai-max-output-tokens", type=int, default=8000)
    openai_group.add_argument("--temperature", type=float, default=0.0)
    openai_group.add_argument(
        "--plain-json-response",
        action="store_true",
        help="Do not send response_format=json_object to the deployment.",
    )
    openai_group.add_argument("--request-delay-seconds", type=float, default=0.2)
    openai_group.add_argument("--max-chars-per-request", type=int, default=16000)
    openai_group.add_argument("--chunk-overlap-chars", type=int, default=600)

    sql_group = parser.add_argument_group("Azure SQL")
    sql_group.add_argument(
        "--sql-connection-secret",
        default=os.getenv("AZURE_SQL_CONNECTION_SECRET"),
        help="Key Vault secret name containing the pyodbc connection string.",
    )
    sql_group.add_argument(
        "--reference-schema",
        default=os.getenv("EVICORE_REFERENCE_SCHEMA", "reference"),
    )
    sql_group.add_argument(
        "--work-schema",
        default=os.getenv("EVICORE_WORK_SCHEMA", "work"),
    )
    sql_group.add_argument("--sql-query-timeout-seconds", type=int, default=1200)
    sql_group.add_argument("--expected-database", help="Exact disposable SQL database name required for SQL loading")
    sql_group.add_argument("--confirm-sql-load", action="store_true",
                           help="Explicitly allow SQL writes after verifying the database")
    sql_group.add_argument(
        "--skip-sql-load",
        action="store_true",
        help="Run extraction and validation without writing to Azure SQL.",
    )

    runtime = parser.add_argument_group("Runtime")
    runtime.add_argument(
        "--work-dir",
        default=None,
        help="Optional local work directory. A temporary folder is used by default.",
    )
    runtime.add_argument(
        "--keep-work-dir",
        action="store_true",
        help="Keep the temporary work directory after a successful run.",
    )
    runtime.add_argument(
        "--max-sections",
        type=int,
        default=None,
        help="Process only the first N sections for a controlled test run.",
    )
    runtime.add_argument(
        "--section-id",
        action="append",
        dest="section_ids",
        default=None,
        help=(
            "Process only the named guideline section. Repeat for multiple sections. "
            "This option is extraction-only and requires --skip-sql-load."
        ),
    )
    runtime.add_argument("--verbose", action="store_true")
    return parser


def validate_arguments(args: argparse.Namespace) -> None:
    require_value(args.storage_account_url, "--storage-account-url")
    if not args.storage_account_url.startswith("https://"):
        raise ValueError("--storage-account-url must be an HTTPS URL.")
    require_value(args.openai_endpoint, "--openai-endpoint")
    require_value(args.openai_deployment, "--openai-deployment")
    if args.openai_auth == "api-key":
        require_value(args.key_vault_url, "--key-vault-url")
        require_value(args.openai_key_secret, "--openai-key-secret")
    if not args.skip_sql_load:
        require_value(args.expected_database, "--expected-database")
        if not args.confirm_sql_load:
            raise ValueError("SQL load is disabled by default. Pass --confirm-sql-load to write to the named disposable database.")
        require_value(args.key_vault_url, "--key-vault-url")
        require_value(args.sql_connection_secret, "--sql-connection-secret")
    if args.max_chars_per_request < 5000:
        raise ValueError("--max-chars-per-request must be at least 5000.")
    if args.chunk_overlap_chars < 0:
        raise ValueError("--chunk-overlap-chars cannot be negative.")
    if args.chunk_overlap_chars >= args.max_chars_per_request:
        raise ValueError("--chunk-overlap-chars must be smaller than max request size.")
    if args.max_sections is not None and args.max_sections < 1:
        raise ValueError("--max-sections must be at least 1.")
    if args.section_ids and args.max_sections is not None:
        raise ValueError("Use either --section-id or --max-sections, not both.")
    if args.section_ids and not args.skip_sql_load:
        raise ValueError(
            "--section-id is extraction-only. Add --skip-sql-load so a partial "
            "section run cannot update the complete SQL snapshot."
        )
    require_identifier(args.reference_schema, "--reference-schema")
    require_identifier(args.work_schema, "--work-schema")


def prepare_work_dir(args: argparse.Namespace, run_id: str) -> Tuple[Path, bool]:
    if args.work_dir:
        path = Path(args.work_dir).expanduser().resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path, False
    path = Path(tempfile.mkdtemp(prefix=f"evicore_{run_id[:8]}_"))
    return path, True


def build_output_prefix(root_prefix: str, started_at: datetime, run_id: str) -> str:
    parts = [part for part in PurePosixPath(root_prefix).parts if part not in ("/", ".")]
    parts.extend(
        [
            started_at.strftime("%Y-%m-%d"),
            f"run_{started_at.strftime('%Y%m%d_%H%M%S')}_{run_id[:8]}",
        ]
    )
    return str(PurePosixPath(*parts))


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    configure_logging(args.verbose)
    validate_arguments(args)

    started_at = utc_now()
    run_id = str(uuid.uuid4())
    work_dir, temporary_work_dir = prepare_work_dir(args, run_id)
    pdf_path = work_dir / Path(args.guideline_blob).name
    summary_path = work_dir / "pipeline_run_summary.json"
    source_blob_path = f"{args.lookup_container}/{args.guideline_blob}"
    run_output_prefix = build_output_prefix(args.output_prefix, started_at, run_id)

    summary = PipelineSummary(
        run_id=run_id,
        script_version=SCRIPT_VERSION,
        status="running",
        started_at_utc=started_at.isoformat(),
        completed_at_utc=None,
        storage_account_url=args.storage_account_url,
        lookup_container=args.lookup_container,
        guideline_blob=args.guideline_blob,
        source_blob_path=source_blob_path,
        source_etag=None,
        source_last_modified_utc=None,
        source_size_bytes=None,
        source_sha256="",
        guideline_version="",
        guideline_effective_date="",
        output_container=args.output_container,
        output_prefix=run_output_prefix,
        work_directory=str(work_dir),
    )

    credential = None
    blob_service = None
    output_files: Dict[str, Path] = {}

    try:
        LOGGER.info("Run ID: %s", run_id)
        LOGGER.info("Source guideline: %s", source_blob_path)
        LOGGER.info("Local work directory: %s", work_dir)

        credential = build_default_credential(args.managed_identity_client_id)
        blob_service = build_blob_service_client(args.storage_account_url, credential)

        properties = download_guideline(
            blob_service,
            args.lookup_container,
            args.guideline_blob,
            pdf_path,
        )
        summary.source_etag = properties["etag"]
        last_modified = properties["last_modified"]
        summary.source_last_modified_utc = (
            last_modified.isoformat() if last_modified is not None else None
        )
        summary.source_size_bytes = properties["size"]
        summary.source_sha256 = sha256_file(pdf_path)
        LOGGER.info("Downloaded %s bytes.", summary.source_size_bytes)

        pages = extract_pdf_pages(pdf_path)
        guideline_version, effective_date = document_metadata(pages)
        summary.page_count = len(pages)
        summary.guideline_version = guideline_version
        summary.guideline_effective_date = effective_date

        chunks = build_chunks(pages)
        if args.section_ids:
            requested_sections = {tidy_text(value).upper() for value in args.section_ids}
            available_sections = {chunk.section_id.upper() for chunk in chunks}
            missing_sections = sorted(requested_sections - available_sections)
            if missing_sections:
                raise ValueError(
                    "Requested section IDs were not found: " + ", ".join(missing_sections)
                )
            chunks = [
                chunk for chunk in chunks
                if chunk.section_id.upper() in requested_sections
            ]
        elif args.max_sections is not None:
            chunks = chunks[: args.max_sections]
        if not chunks:
            raise RuntimeError("No guideline sections were found in the PDF.")
        summary.chunk_count = len(chunks)
        LOGGER.info("Segmented %s pages into %s guideline sections.", len(pages), len(chunks))

        openai_client = build_openai_client(args, credential)
        preflight_openai_access(
            openai_client,
            require_value(args.openai_deployment, "--openai-deployment"),
            args.openai_auth,
        )
        raw_inventory, raw_conditions, raw_rules, extraction_reviews = extract_guideline(
            client=openai_client,
            deployment=args.openai_deployment,
            chunks=chunks,
            max_chars_per_request=args.max_chars_per_request,
            overlap_chars=args.chunk_overlap_chars,
            use_json_mode=not args.plain_json_response,
            max_output_tokens=args.openai_max_output_tokens,
            temperature=args.temperature,
            request_delay_seconds=args.request_delay_seconds,
        )
        raw_inventory, raw_conditions, raw_rules, extraction_reviews = recover_failed_extraction_chunks(
            client=openai_client,
            deployment=args.openai_deployment,
            chunks=chunks,
            raw_inventory=raw_inventory,
            raw_conditions=raw_conditions,
            raw_rules=raw_rules,
            extraction_reviews=extraction_reviews,
            max_chars_per_request=args.max_chars_per_request,
            overlap_chars=args.chunk_overlap_chars,
            use_json_mode=not args.plain_json_response,
            max_output_tokens=args.openai_max_output_tokens,
            temperature=args.temperature,
            request_delay_seconds=args.request_delay_seconds,
        )
        # Recovery splitting can return the same clinical rule from overlapping
        # fallback pieces. Collapse only exact clinical duplicates before evidence
        # verification; distinct schedules/qualifiers remain separate.
        raw_rules = merge_raw_rule_duplicates(raw_rules)

        summary.extracted_condition_count = len(raw_conditions)
        summary.extracted_rule_count = len(raw_rules)

        chunk_by_id = {chunk.chunk_id: chunk for chunk in chunks}
        recommendation_inventory, inventory_reviews = verify_inventory_items(
            raw_inventory,
            chunk_by_id,
        )
        conditions, condition_reviews = verify_conditions(
            raw_conditions,
            chunk_by_id,
            guideline_version,
            source_blob_path,
        )
        activities, rules, rule_reviews = verify_care_rules(
            raw_rules,
            chunk_by_id,
            conditions,
            guideline_version,
            source_blob_path,
        )
        add_conditions_missing_from_rule_list(conditions, rules)

        expected_nonempty_inventory = any(
            text_has_actionable_recommendation_signal(chunk.text) for chunk in chunks
        )
        completeness, completeness_reviews = completeness_reconciliation(
            recommendation_inventory,
            rules,
            expected_nonempty=expected_nonempty_inventory,
        )

        priority_coverage, priority_reviews = priority_condition_coverage(
            chunks,
            conditions,
            rules,
        )
        reviews = (
            extraction_reviews
            + inventory_reviews
            + condition_reviews
            + rule_reviews
            + completeness_reviews
            + priority_reviews
        )
        coverage = coverage_report(chunks, conditions, rules)
        summary.verified_condition_count = len(conditions)
        summary.verified_rule_count = len(rules)
        summary.activity_count = len(activities)
        summary.raw_inventory_item_count = len(raw_inventory)
        summary.inventory_item_count = len(recommendation_inventory)
        summary.rejected_inventory_item_count = sum(
            1 for item in reviews if item.item_type == "inventory_item"
        )
        summary.rejected_rule_count = sum(
            1 for item in reviews if item.item_type == "care_rule"
        )
        summary.normalization_warning_count = sum(
            1 for item in reviews if item.item_type == "normalization_warning"
        )
        summary.completeness_gap_count = int(completeness["completeness_gap_count"])
        summary.inventory_unmatched_rule_count = int(completeness["unmatched_verified_rule_count"])
        summary.review_count = len(reviews)
        summary.missing_section_count = len(coverage["missing_sections"])

        output_files = create_output_files(
            work_dir=work_dir,
            chunks=chunks,
            recommendation_inventory=recommendation_inventory,
            raw_conditions=raw_conditions,
            raw_rules=raw_rules,
            conditions=conditions,
            activities=activities,
            rules=rules,
            reviews=reviews,
            coverage=coverage,
            priority_coverage=priority_coverage,
            completeness=completeness,
        )

        # A validation-only run must obey the same extraction/completeness safety
        # boundary as a SQL load. Otherwise authentication failures or an empty
        # extraction can be written as status=success merely because SQL was skipped.
        fatal_extraction_errors = [
            item for item in reviews
            if item.item_type in {"inventory_error", "extraction_error"}
        ]
        if fatal_extraction_errors:
            failed_details = failed_extraction_details(
                fatal_extraction_errors,
                chunk_by_id,
            )
            raise RuntimeError(
                "Guideline extraction validation failed. Inventory/extraction errors remain "
                f"for: {', '.join(failed_details)}"
            )

        source_verification_errors = [
            item for item in reviews
            if item.item_type in {"inventory_item", "care_rule"}
        ]
        if source_verification_errors:
            raise RuntimeError(
                "Guideline extraction validation failed: one or more inventory/care-rule "
                "candidates still failed source-evidence verification. Review "
                "needs_review.jsonl. Normalization warnings alone do not block promotion."
            )

        if expected_nonempty_inventory and not recommendation_inventory:
            raise RuntimeError(
                "Guideline extraction validation failed: selected source sections contain "
                "actionable recommendation text but the verified recommendation inventory is empty."
            )
        if expected_nonempty_inventory and not rules:
            raise RuntimeError(
                "Guideline extraction validation failed: selected source sections contain "
                "actionable recommendation text but no verified care rules were produced."
            )
        if int(completeness["completeness_gap_count"]) > 0:
            raise RuntimeError(
                "Guideline extraction validation failed: one or more recommendation inventory "
                "items are missing from the verified care-rule set. Review "
                "completeness_reconciliation.json."
            )

        if not args.skip_sql_load:
            extraction_errors = [
                item for item in reviews
                if item.item_type in {"inventory_error", "extraction_error"}
            ]
            if extraction_errors:
                failed_details = failed_extraction_details(
                    extraction_errors,
                    chunk_by_id,
                )
                raise RuntimeError(
                    "Azure SQL load blocked because the recommendation inventory or guideline "
                    "extraction was incomplete. Failed chunks: "
                    f"{', '.join(failed_details)}"
                )
            inventory_item_errors = [
                item for item in reviews if item.item_type == "inventory_item"
            ]
            rule_item_errors = [
                item for item in reviews if item.item_type == "care_rule"
            ]
            if inventory_item_errors or rule_item_errors:
                raise RuntimeError(
                    "Azure SQL load blocked because one or more recommendation inventory/care-rule "
                    "candidates failed source-evidence verification. Review needs_review.jsonl."
                )
            completeness_gaps = [
                item for item in reviews if item.item_type == "completeness_gap"
            ]
            if completeness_gaps:
                raise RuntimeError(
                    "Azure SQL load blocked because recommendation inventory items are missing "
                    "from the verified care-rule set. Review completeness_reconciliation.json."
                )
            if not conditions:
                raise RuntimeError(
                    "Azure SQL load blocked because no verified conditions were extracted."
                )
            if not rules:
                raise RuntimeError(
                    "Azure SQL load blocked because no verified care rules were extracted."
                )

            connection_string = get_secret(
                require_value(args.key_vault_url, "--key-vault-url"),
                require_value(args.sql_connection_secret, "--sql-connection-secret"),
                credential,
            )
            sql_counts = load_to_azure_sql(
                connection_string=connection_string,
                reference_schema=args.reference_schema,
                work_schema=args.work_schema,
                run_id=run_id,
                source_blob_path=source_blob_path,
                source_sha256=summary.source_sha256,
                guideline_version=guideline_version,
                started_at=started_at,
                conditions=conditions,
                activities=activities,
                rules=rules,
                reviews=reviews,
                query_timeout_seconds=args.sql_query_timeout_seconds,
                expected_database=args.expected_database,
            )
            summary.sql_loaded = True
            write_json(work_dir / "sql_load_summary.json", sql_counts)
            output_files["sql_load_summary"] = work_dir / "sql_load_summary.json"
            LOGGER.info("Azure SQL load completed: %s", sql_counts)

        summary.status = "success"
        summary.completed_at_utc = utc_now().isoformat()
        write_json(summary_path, asdict(summary))
        output_files["pipeline_run_summary"] = summary_path

        if not args.skip_output_upload:
            for name, local_path in output_files.items():
                blob_name = str(PurePosixPath(run_output_prefix, local_path.name))
                location = upload_file(
                    blob_service,
                    args.output_container,
                    blob_name,
                    local_path,
                )
                summary.uploaded_blobs.append(location)
                LOGGER.info("Uploaded %s: %s", name, location)

            write_json(summary_path, asdict(summary))
            summary_blob_name = str(PurePosixPath(run_output_prefix, summary_path.name))
            upload_file(
                blob_service,
                args.output_container,
                summary_blob_name,
                summary_path,
            )

        LOGGER.info(
            "Completed with %s conditions, %s activities, %s care rules, and %s review rows.",
            len(conditions),
            len(activities),
            len(rules),
            len(reviews),
        )
        LOGGER.info("Run outputs: %s", run_output_prefix)

        if temporary_work_dir and not args.keep_work_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
        else:
            LOGGER.info("Local files kept at %s", work_dir)
        return 0

    except Exception as exc:
        LOGGER.exception("Pipeline failed.")
        summary.status = "failed"
        summary.completed_at_utc = utc_now().isoformat()
        summary.error_message = str(exc)
        try:
            write_json(summary_path, asdict(summary))
            if blob_service is not None and not args.skip_output_upload:
                summary_blob_name = str(PurePosixPath(run_output_prefix, summary_path.name))
                upload_file(
                    blob_service,
                    args.output_container,
                    summary_blob_name,
                    summary_path,
                )
        except Exception:
            LOGGER.exception("Could not write the failure summary.")
        LOGGER.error("Local failure files are in %s", work_dir)
        return 1
    finally:
        if credential is not None:
            try:
                credential.close()
            except Exception:
                pass


if __name__ == "__main__":
    sys.exit(main())
