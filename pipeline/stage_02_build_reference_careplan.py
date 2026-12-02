#!/usr/bin/env python3
"""
Build the eviCore care plan from the rules already extracted into SQL Server.

This runs the whole build in one pass. It reads the extracted rules, cleans
them into a long table, flows parent conditions down to their subtypes, adds
the shared high-risk scans that the guideline states only once, removes
duplicates, and writes the final care plan plus a wide weeks-by-conditions
grid.

Nothing here touches the PDF or the language model. It works only on the rules
already sitting in SQL Server.

The four stages, in order:

  1. Consolidate  read the extracted rules, clean the billing codes, and build
                  the long care-plan table.
  2. Parent flow  copy a parent condition's shared scans down to its severity
                  subtypes, for example the obesity classes under BMI over 30.
  3. Baseline     add the routine early-pregnancy scans to every high-risk
                  condition, since the guideline lists them once rather than
                  under each condition.
  4. Deduplicate  collapse rows that describe the same scan in the same week,
                  keeping the one with the fullest timing wording.

The tables are reused between runs. Each run clears its own rows first (matched
on run id) and inserts the fresh set, so you get a clean refresh without
dropping and recreating the tables. The wide grid is the one exception: its
columns depend on which conditions are present, so it is rebuilt each run.

The database connection comes from Azure Key Vault. The vault holds four
secrets: sql-server, sql-database, sql-username, and sql-password. You do not
need to export a connection string. Set KEYVAULT_NAME only if your vault is not
the default below.

Run it like this:

    python Evicore_build_careplan.py --run-id 00000000-0000-0000-0000-000000000001

The run id must be a GUID.
"""

from __future__ import annotations

import argparse
import json
import re
import os
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple


# No environment-specific Key Vault defaults are included in the public release.


# ---------------------------------------------------------------------------
# Clinical settings. These are the decisions a person should be able to read
# and change without touching the rest of the code, so they live up here.
# ---------------------------------------------------------------------------

# Parent conditions and the subtypes that inherit their shared scans. A patient
# with Class II obesity is still a "BMI over 30" patient, so she gets the
# parent's early scans plus her own class-specific ones. Names must match the
# condition_name values in the data exactly.
PARENT_CHILD_MAP: Dict[str, List[str]] = {
    "Pre-pregnancy BMI ≥30 kg/m2": [
        "Class I Obesity (BMI 30-34.9)",
        "Class II Obesity (BMI 35-39.9)",
        "Class III Obesity (BMI ≥40)",
    ],
    "Previous Cesarean section and/or uterine scar": [
        "Previous Cesarean section and/or uterine scar with normal/low risk pregnancy",
        "Previous Cesarean section and/or uterine scar with high risk pregnancy",
    ],
}

# The routine early-pregnancy scans every high-risk pregnancy receives. The
# guideline states these once under its high-risk section rather than repeating
# them under diabetes, obesity, and so on, so we add them where they are
# missing. These match what the manual mapping sheet applied by hand.
BASELINE_SCANS: List[Dict[str, Any]] = [
    {
        "test_name": "Complete first-trimester ultrasound",
        "cpt_codes": "76801, 76802, 76813, 76817",
        "week_label": "12-15 weeks",
        "week_sort": 12.0,
        "timing_text": "if <14 weeks and a complete ultrasound has not yet been performed",
    },
    {
        "test_name": "Dating ultrasound",
        "cpt_codes": "76801, 76815, 76817",
        "week_label": "14-16 weeks",
        "week_sort": 14.0,
        "timing_text": "",
    },
    {
        "test_name": "Fetal anatomic scan (MFM)",
        "cpt_codes": "76811",
        "week_label": "16",
        "week_sort": 16.0,
        "timing_text": "at >=16 weeks",
    },
    {
        "test_name": "Standard fetal anatomic scan",
        "cpt_codes": "76805",
        "week_label": "18",
        "week_sort": 18.0,
        "timing_text": "at >=18 weeks",
    },
]

# A condition is high risk when its name contains one of these phrases. This is
# how diabetes, obesity, hypertension, and the rest pick up the baseline scans.
HIGH_RISK_MATCHERS: List[str] = [
    "diabet", "obesity", "bmi", "hypertens", "preeclampsia", "eclampsia",
    "stillbirth", "ivf", "infertility", "advanced maternal age",
    "multiple pregnan", "multiple gestation", "dichorionic", "monochorionic",
    "prior cesarean", "previous cesarean", "recurrent pregnancy loss",
]

# A condition that matches a high-risk phrase but also contains one of these is
# treated as low risk, so it does not inherit the detailed anatomy scan when its
# own rule calls for the standard one. This keeps uncomplicated twins and
# normal-risk cesareans from getting scans they should not have.
LOW_RISK_EXCLUSIONS: List[str] = [
    "uncomplicated", "normal/low risk", "normal / low risk",
    "low risk", "low-risk",
]

# The detailed anatomy scan and the standard anatomy scan fill the same slot in
# a plan. If a condition already has one from its own rule, we do not add the
# other as a baseline.
STANDARD_ANATOMY_CODE = "76805"
DETAILED_ANATOMY_CODE = "76811"


def log(message: str) -> None:
    print(message, flush=True)


# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------

def clean_cpt_codes(raw: str) -> str:
    """
    Turn whatever was stored for the billing codes into a clean, comma-separated
    list of five-digit codes. The source might be a JSON array, a plain list, or
    a messy string with brackets and quotes. We pull out every five-digit
    number, drop repeats, and keep the order they appeared in.
    """
    if not raw:
        return ""
    text = str(raw)
    try:
        parsed = json.loads(text)
        if isinstance(parsed, list):
            text = " ".join(str(part) for part in parsed)
    except (json.JSONDecodeError, TypeError):
        pass

    seen = set()
    ordered = []
    for code in re.findall(r"\b\d{5}\b", text):
        if code not in seen:
            seen.add(code)
            ordered.append(code)
    return ", ".join(ordered)


def codes_as_set(codes: str) -> str:
    """A sorted, comma-joined set of the codes, so two lists compare equal
    regardless of order or spacing."""
    return ",".join(sorted(set(re.findall(r"\b\d{5}\b", str(codes or "")))))


def week_sort_key(week_label: str, start_week: Optional[float]) -> Optional[float]:
    """A number to sort a week band by. Use the rule's start week when we have
    it, otherwise the first number in the label. Bands with no number sort last."""
    if start_week is not None:
        return float(start_week)
    match = re.search(r"\d+(?:\.\d+)?", str(week_label))
    return float(match.group()) if match else None


def build_cell(test_name: str, cpt_codes: str, timing: str, frequency: str) -> str:
    """Assemble the readable cell text: the test, its codes, and the timing or
    frequency when one was given."""
    parts = [test_name.strip()] if test_name else []
    if cpt_codes:
        parts.append(cpt_codes)
    detail = (timing or "").strip() or (frequency or "").strip()
    if detail:
        parts.append(detail)
    return " - ".join(part for part in parts if part)


def is_high_risk(condition_name: str) -> bool:
    name = (condition_name or "").lower()
    if any(phrase in name for phrase in LOW_RISK_EXCLUSIONS):
        return False
    return any(phrase in name for phrase in HIGH_RISK_MATCHERS)


# ---------------------------------------------------------------------------
# Database connection, read from Key Vault
# ---------------------------------------------------------------------------

def _vault_name_from_url(value: str) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    host = text.split("://", 1)[-1].split("/", 1)[0]
    return host.split(".", 1)[0].strip()


def _resolve_vault_url(vault_name: str) -> str:
    name = (vault_name or "").strip()
    if not name:
        raise ValueError("A Key Vault name is required when KEYVAULT_URL is unset.")
    command = ["az", "keyvault", "show", "--name", name,
               "--query", "properties.vaultUri", "--output", "tsv"]
    try:
        result = subprocess.run(command, check=False, capture_output=True,
                                text=True, timeout=30)
        resolved = (result.stdout or "").strip()
        if result.returncode == 0 and resolved:
            return resolved.rstrip("/") + "/"
    except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
        log(f"[WARN] Could not reach the Azure CLI to look up the vault: {exc}")
    return f"https://{name}.vault.azure.net/"


def _secret_client():
    from azure.identity import DefaultAzureCredential
    from azure.keyvault.secrets import SecretClient

    vault_name = os.getenv("KEYVAULT_NAME", "").strip()
    vault_url = os.getenv("KEYVAULT_URL", "").strip()
    if not vault_url and not vault_name:
        raise RuntimeError("Set KEYVAULT_URL or KEYVAULT_NAME before running Step 02.")
    if vault_url and vault_name and _vault_name_from_url(vault_url).lower() != vault_name.lower():
        raise RuntimeError("KEYVAULT_URL and KEYVAULT_NAME refer to different Key Vaults.")
    if not vault_url:
        vault_url = _resolve_vault_url(vault_name)
    vault_name = vault_name or _vault_name_from_url(vault_url)

    log(f"[CONFIG] vault name: {vault_name}")
    log(f"[CONFIG] vault url : {vault_url}")

    return SecretClient(
        vault_url=vault_url,
        credential=DefaultAzureCredential(exclude_interactive_browser_credential=True),
    )


def get_connection():
    import pyodbc

    pyodbc.pooling = False
    secrets = _secret_client()
    server = secrets.get_secret("sql-server").value
    database = secrets.get_secret("sql-database").value
    username = secrets.get_secret("sql-username").value
    password = secrets.get_secret("sql-password").value

    driver = os.getenv("SQL_ODBC_DRIVER", "ODBC Driver 18 for SQL Server")
    connection_string = (
        f"DRIVER={{{driver}}};"
        f"SERVER={server};"
        f"DATABASE={database};"
        f"UID={username};"
        f"PWD={password};"
        "Encrypt=yes;"
        "TrustServerCertificate=no;"
        "Connection Timeout=30;"
        "ConnectRetryCount=3;"
        "ConnectRetryInterval=10;"
    )
    connection = pyodbc.connect(connection_string)
    connection.autocommit = False
    return connection


# ---------------------------------------------------------------------------
# One table creator. These tables are reused across runs; each run clears its
# own rows by run id before inserting, so this only creates them the first time.
# ---------------------------------------------------------------------------

def ensure_plan_table(cursor: Any, schema: str, table_name: str) -> None:
    full = f"[{schema}].[{table_name}]"
    cursor.execute(f"""
IF OBJECT_ID('{schema}.{table_name}', 'U') IS NULL
CREATE TABLE {full} (
    plan_row_id    BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
    week_label     NVARCHAR(40)  NOT NULL,
    week_sort      FLOAT         NULL,
    condition_name NVARCHAR(300) NOT NULL,
    test_name      NVARCHAR(300) NOT NULL,
    cpt_codes      NVARCHAR(200) NOT NULL,
    timing_text    NVARCHAR(300) NULL,
    frequency      NVARCHAR(300) NULL,
    cell_text      NVARCHAR(600) NOT NULL,
    source_section VARCHAR(40)   NULL,
    source_page    INT           NULL,
    inherited      BIT           NOT NULL,
    run_id         UNIQUEIDENTIFIER NOT NULL,
    built_at       DATETIME2     NOT NULL
);
""")


def refresh_rows(cursor: Any, schema: str, table_name: str, run_id: str,
                 rows: List[Dict[str, Any]]) -> None:
    """Clear this run's rows from the table, then insert the given set."""
    full = f"[{schema}].[{table_name}]"
    now = datetime.now(timezone.utc)

    cursor.execute(f"DELETE FROM {full} WHERE run_id = ?", run_id)

    insert = (
        f"INSERT INTO {full} "
        f"(week_label, week_sort, condition_name, test_name, cpt_codes, "
        f" timing_text, frequency, cell_text, source_section, source_page, "
        f" inherited, run_id, built_at) "
        f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    for row in rows:
        cursor.execute(
            insert,
            row["week_label"], row.get("week_sort"), row["condition_name"],
            row["test_name"], row["cpt_codes"], row.get("timing_text"),
            row.get("frequency"), row["cell_text"], row.get("source_section"),
            row.get("source_page"), int(row.get("inherited") or 0),
            run_id, now,
        )


# ---------------------------------------------------------------------------
# Stage 1: consolidate the extracted rules into clean long rows
# ---------------------------------------------------------------------------

def read_extracted_rules(cursor: Any, schema: str) -> List[Dict[str, Any]]:
    table = f"[{schema}].[evicore_condition_care_rule]"
    cursor.execute(
        f"SELECT condition_name, test_name, cpt_codes_json, start_week, end_week, "
        f"       timing_text, frequency, section_id, source_page "
        f"FROM {table} WHERE is_current = 1"
    )
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, record)) for record in cursor.fetchall()]


def consolidate(rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    long_rows: List[Dict[str, Any]] = []

    for rule in rules:
        condition = (rule.get("condition_name") or "").strip()
        test_name = (rule.get("test_name") or "").strip()
        if not condition or not test_name:
            continue

        cpt_codes = clean_cpt_codes(rule.get("cpt_codes_json") or "")
        timing = (rule.get("timing_text") or "").strip()
        frequency = (rule.get("frequency") or "").strip()

        start_week = rule.get("start_week")
        end_week = rule.get("end_week")
        if start_week is not None and end_week is not None and start_week != end_week:
            week_label = f"{int(start_week)}-{int(end_week)} weeks"
        elif start_week is not None:
            week_label = str(int(start_week))
        else:
            week_label = "at diagnosis"

        long_rows.append({
            "week_label": week_label,
            "week_sort": week_sort_key(week_label, start_week),
            "condition_name": condition,
            "test_name": test_name,
            "cpt_codes": cpt_codes,
            "timing_text": timing,
            "frequency": frequency,
            "cell_text": build_cell(test_name, cpt_codes, timing, frequency),
            "source_section": rule.get("section_id"),
            "source_page": rule.get("source_page"),
            "inherited": 0,
        })

    return long_rows


# ---------------------------------------------------------------------------
# Stage 2: flow parent conditions down to their subtypes
# ---------------------------------------------------------------------------

def child_already_has(child_rows: List[Dict[str, Any]],
                      parent_row: Dict[str, Any]) -> bool:
    parent_test = (parent_row.get("test_name") or "").strip().lower()
    parent_codes = codes_as_set(parent_row.get("cpt_codes"))
    for row in child_rows:
        if (row.get("test_name") or "").strip().lower() == parent_test:
            return True
        if parent_codes and codes_as_set(row.get("cpt_codes")) == parent_codes:
            return True
    return False


def add_parent_inheritance(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_condition: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_condition.setdefault(row["condition_name"], []).append(row)

    inherited: List[Dict[str, Any]] = []
    for parent_name, children in PARENT_CHILD_MAP.items():
        parent_rows = by_condition.get(parent_name, [])
        if not parent_rows:
            log(f"[PARENT] parent not found, skipping: {parent_name}")
            continue
        for child_name in children:
            child_rows = by_condition.get(child_name, [])
            for parent_row in parent_rows:
                if child_already_has(child_rows, parent_row):
                    continue
                new_row = dict(parent_row)
                new_row["condition_name"] = child_name
                new_row["source_section"] = "inherited-from-parent"
                new_row["inherited"] = 1
                inherited.append(new_row)

    return inherited


# ---------------------------------------------------------------------------
# Stage 3: add the high-risk baseline scans
# ---------------------------------------------------------------------------

def add_baseline_scans(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    by_condition: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        by_condition.setdefault(row["condition_name"], []).append(row)

    added: List[Dict[str, Any]] = []
    for condition_name, condition_rows in by_condition.items():
        if not is_high_risk(condition_name):
            continue

        # compare by normalised scan name, so a scan the child already has from
        # its own rule or from parent inheritance is recognised even when the
        # wording or code list differs slightly
        have_scans = {normalise_test_name(r.get("test_name")) for r in condition_rows}
        have_codes = {codes_as_set(r.get("cpt_codes")) for r in condition_rows}

        all_codes = " ".join(str(r.get("cpt_codes") or "") for r in condition_rows)
        has_standard = STANDARD_ANATOMY_CODE in all_codes
        has_detailed = DETAILED_ANATOMY_CODE in all_codes

        for baseline in BASELINE_SCANS:
            scan_key = normalise_test_name(baseline["test_name"])
            code_key = codes_as_set(baseline["cpt_codes"])

            if scan_key in have_scans or (code_key and code_key in have_codes):
                continue

            # do not add the detailed anatomy scan if the condition already has
            # the standard one, and vice versa
            if DETAILED_ANATOMY_CODE in baseline["cpt_codes"] and has_standard:
                continue
            if (STANDARD_ANATOMY_CODE in baseline["cpt_codes"]
                    and has_detailed
                    and DETAILED_ANATOMY_CODE not in baseline["cpt_codes"]):
                continue

            cell = f"{baseline['test_name']} - {baseline['cpt_codes']}"
            if baseline["timing_text"]:
                cell += f" - {baseline['timing_text']}"

            added.append({
                "week_label": baseline["week_label"],
                "week_sort": baseline["week_sort"],
                "condition_name": condition_name,
                "test_name": baseline["test_name"],
                "cpt_codes": baseline["cpt_codes"],
                "timing_text": baseline["timing_text"],
                "frequency": "",
                "cell_text": cell,
                "source_section": "baseline-high-risk",
                "source_page": None,
                "inherited": 1,
            })

    return added


# ---------------------------------------------------------------------------
# Stage 4: remove duplicate rows
# ---------------------------------------------------------------------------

def normalise_test_name(test_name: str) -> str:
    """
    Map the various wordings of the same scan to one label, so that a parent's
    "Complete first trimester anatomy ultrasound" and a baseline's "Complete
    first-trimester ultrasound" count as the same scan when we remove
    duplicates. Anything not listed keeps its own name.
    """
    name = (test_name or "").strip().lower()
    if "first" in name and "trimester" in name:
        return "first trimester ultrasound"
    if "dating" in name:
        return "dating ultrasound"
    if "detailed" in name and "anatomic" in name:
        return "detailed anatomic scan"
    if "anatomic scan (mfm)" in name:
        return "detailed anatomic scan"
    if "standard" in name and "anatomic" in name:
        return "standard anatomic scan"
    return name


def dedup_key(row: Dict[str, Any]) -> Tuple[str, str, str]:
    """
    Two rows are the same recommendation when they are for the same condition,
    the same scan (by normalised name), and the same week band. Billing codes
    are left out of the key on purpose: the same early scan can carry a slightly
    different code list under a parent versus a baseline, and we still want to
    collapse those to one row.
    """
    return (
        (row.get("condition_name") or "").strip().lower(),
        normalise_test_name(row.get("test_name")),
        (row.get("week_label") or "").strip().lower(),
    )


def deduplicate(rows: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(dedup_key(row), []).append(row)

    def richness(row: Dict[str, Any]) -> Tuple[int, int, int]:
        # prefer a row from the guideline over an inherited one, then the fuller
        # code list, then the fuller timing wording
        own = 0 if row.get("inherited") else 1
        code_count = len(codes_as_set(row.get("cpt_codes")).split(",")) \
            if codes_as_set(row.get("cpt_codes")) else 0
        timing_len = len((row.get("timing_text") or "").strip())
        return (own, code_count, timing_len)

    kept: List[Dict[str, Any]] = []
    removed = 0
    for group in groups.values():
        if len(group) == 1:
            kept.append(group[0])
            continue
        best = max(group, key=richness)
        kept.append(best)
        removed += len(group) - 1

    return kept, removed


# ---------------------------------------------------------------------------
# The wide grid, rebuilt each run because its columns depend on the conditions
# ---------------------------------------------------------------------------

def rebuild_grid(cursor: Any, schema: str, rows: List[Dict[str, Any]]) -> None:
    full = f"[{schema}].[evicore_care_plan_grid]"

    conditions = sorted({row["condition_name"] for row in rows})

    # group rows into week bands, stacking multiple activities in one cell
    bands: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        label = row["week_label"]
        band = bands.setdefault(label, {
            "week_label": label,
            "week_sort": row.get("week_sort"),
            "cells": {},
        })
        cells = band["cells"]
        if row["condition_name"] in cells:
            cells[row["condition_name"]] += "\n" + row["cell_text"]
        else:
            cells[row["condition_name"]] = row["cell_text"]

    ordered_bands = sorted(
        bands.values(),
        key=lambda b: (b["week_sort"] is None, b["week_sort"] or 0),
    )

    # give each condition a safe, unique column name
    column_names: Dict[str, str] = {}
    used = set()
    for condition in conditions:
        safe = re.sub(r"[^0-9A-Za-z]+", "_", condition).strip("_")[:100] or "condition"
        candidate = safe
        suffix = 2
        while candidate.lower() in used:
            candidate = f"{safe}_{suffix}"
            suffix += 1
        used.add(candidate.lower())
        column_names[condition] = candidate

    cursor.execute(f"IF OBJECT_ID('{schema}.evicore_care_plan_grid', 'U') IS NOT NULL "
                   f"DROP TABLE {full}")

    column_ddl = ",\n    ".join(
        f"[{column_names[c]}] NVARCHAR(600) NULL" for c in conditions
    )
    cursor.execute(
        f"CREATE TABLE {full} (\n"
        f"    grid_row_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,\n"
        f"    week_label NVARCHAR(40) NOT NULL,\n"
        f"    week_sort FLOAT NULL"
        + (",\n    " + column_ddl if conditions else "")
        + "\n);"
    )

    condition_cols = [column_names[c] for c in conditions]
    col_list = ", ".join(f"[{name}]" for name in ["week_label", "week_sort"] + condition_cols)
    placeholders = ", ".join(["?"] * (2 + len(condition_cols)))
    insert = f"INSERT INTO {full} ({col_list}) VALUES ({placeholders})"

    for band in ordered_bands:
        values: List[Any] = [band["week_label"], band["week_sort"]]
        for condition in conditions:
            values.append(band["cells"].get(condition))
        cursor.execute(insert, *values)


# ---------------------------------------------------------------------------
# Run everything
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build the eviCore care plan in one pass, from extracted rules."
    )
    parser.add_argument("--source-schema", default="reference",
                        help="Schema holding the extracted rule table.")
    parser.add_argument("--target-schema", default="dbo",
                        help="Schema where the care-plan tables live.")
    parser.add_argument("--expected-database", required=True,
                        help="Exact database name of the disposable research database")
    parser.add_argument("--confirm-grid-rebuild", action="store_true",
                        help="Allow rebuilding the shared wide care-plan grid")
    parser.add_argument("--run-id", required=True,
                        help="A GUID tagging this build.")
    parser.add_argument("--conditions", default="",
                        help="Optional comma-separated filter. Leave blank for all.")
    args = parser.parse_args()
    if not args.confirm_grid_rebuild:
        parser.error("Step 02 rebuilds a shared grid. Pass --confirm-grid-rebuild after reviewing the target database.")

    wanted = {c.strip().lower() for c in args.conditions.split(",") if c.strip()}

    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT DB_NAME()")
        actual_database = str(cursor.fetchone()[0])
        if actual_database.casefold() != args.expected_database.casefold():
            raise RuntimeError(f"Connected to {actual_database!r}, expected {args.expected_database!r}. No tables modified.")
        source = args.source_schema
        target = args.target_schema
        run_id = args.run_id

        # make sure the four long tables exist (created only on first run)
        for table_name in ("evicore_care_plan_long",
                            "evicore_care_plan_long_family",
                            "evicore_care_plan_long_enriched",
                            "evicore_care_plan_long_final"):
            ensure_plan_table(cursor, target, table_name)
        conn.commit()

        # Stage 1: consolidate
        rules = read_extracted_rules(cursor, source)
        if wanted:
            rules = [r for r in rules
                     if (r.get("condition_name") or "").strip().lower() in wanted]
        long_rows = consolidate(rules)
        refresh_rows(cursor, target, "evicore_care_plan_long", run_id, long_rows)
        conn.commit()
        log(f"[STAGE 1] consolidated rows: {len(long_rows)}")

        # Stage 2: parent inheritance
        parent_rows = add_parent_inheritance(long_rows)
        family_rows = long_rows + parent_rows
        refresh_rows(cursor, target, "evicore_care_plan_long_family", run_id, family_rows)
        conn.commit()
        log(f"[STAGE 2] parent-inherited rows added: {len(parent_rows)}")

        # Stage 3: baseline high-risk scans
        baseline_rows = add_baseline_scans(family_rows)
        enriched_rows = family_rows + baseline_rows
        refresh_rows(cursor, target, "evicore_care_plan_long_enriched", run_id, enriched_rows)
        conn.commit()
        log(f"[STAGE 3] baseline rows added: {len(baseline_rows)}")

        # Stage 4: deduplicate
        final_rows, removed = deduplicate(enriched_rows)
        refresh_rows(cursor, target, "evicore_care_plan_long_final", run_id, final_rows)
        conn.commit()
        log(f"[STAGE 4] duplicates removed: {removed}")
        log(f"[STAGE 4] final rows: {len(final_rows)}")

        # wide grid from the final rows
        rebuild_grid(cursor, target, final_rows)
        conn.commit()
        grid_conditions = len({r["condition_name"] for r in final_rows})
        log(f"[GRID] rebuilt with {grid_conditions} conditions")

    finally:
        conn.close()

    log("[DONE] care plan build complete.")


if __name__ == "__main__":
    main()
