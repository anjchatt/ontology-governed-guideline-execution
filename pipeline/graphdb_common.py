#!/usr/bin/env python3
"""Shared SQL Server and Key Vault helpers for the all-condition GraphDB pipeline."""
from __future__ import annotations

import argparse
import os
import re
import uuid
from typing import Any, Iterable, List, Optional, Sequence, Tuple

import pyodbc

try:
    from azure.identity import DefaultAzureCredential
    from azure.keyvault.secrets import SecretClient
except ImportError:  # pragma: no cover
    DefaultAzureCredential = None
    SecretClient = None

DEFAULT_KEY_VAULT_URL = None
DEFAULT_SQL_CONNECTION_SECRET = None
GRAPH_SCHEMA = "graph"


def add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--key-vault-url", default=os.getenv("KEYVAULT_URL", DEFAULT_KEY_VAULT_URL))
    parser.add_argument("--sql-connection-secret", default=os.getenv("SQL_CONNECTION_SECRET", DEFAULT_SQL_CONNECTION_SECRET))
    parser.add_argument("--sql-connection-string", default=os.getenv("SQL_CONNECTION_STRING"))


def get_connection_string(args: Any) -> str:
    if getattr(args, "sql_connection_string", None):
        return args.sql_connection_string
    if not getattr(args, "key_vault_url", None) or not getattr(args, "sql_connection_secret", None):
        raise RuntimeError("Provide --sql-connection-string, or configure KEYVAULT_URL and SQL_CONNECTION_SECRET.")
    if DefaultAzureCredential is None or SecretClient is None:
        raise RuntimeError(
            "azure-identity and azure-keyvault-secrets are required unless "
            "--sql-connection-string is supplied."
        )
    credential = DefaultAzureCredential(exclude_interactive_browser_credential=True)
    client = SecretClient(vault_url=args.key_vault_url, credential=credential)
    value = client.get_secret(args.sql_connection_secret).value
    if not value:
        raise RuntimeError(f"Key Vault secret is empty: {args.sql_connection_secret}")
    return value


def connect(args: Any, autocommit: bool = False) -> pyodbc.Connection:
    pyodbc.pooling = False
    conn = pyodbc.connect(get_connection_string(args), timeout=30)
    conn.autocommit = autocommit
    return conn


def ensure_schema(cur: pyodbc.Cursor, schema: str = GRAPH_SCHEMA) -> None:
    cur.execute(
        "IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = ?) "
        "EXEC('CREATE SCHEMA [" + schema.replace("'", "''") + "]')",
        schema,
    )


def normalize_text(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).replace("\u2013", "-").replace("\u2014", "-")
    text = re.sub(r"\s+", " ", text).strip().lower()
    return text


def normalize_codes(raw: Any) -> Tuple[str, List[str]]:
    import json

    if raw is None:
        return "[]", []
    text = str(raw).strip()
    codes: List[str] = []
    if text:
        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                codes = [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            codes = re.findall(r"\b\d{5}\b", text)
    codes = sorted(set(codes))
    return json.dumps(codes, separators=(",", ":")), codes


def scalar(cur: pyodbc.Cursor, sql: str, *params: Any) -> Any:
    cur.execute(sql, *params)
    row = cur.fetchone()
    return None if row is None else row[0]


def rows_as_dicts(cur: pyodbc.Cursor, sql: str, *params: Any) -> List[dict]:
    cur.execute(sql, *params)
    columns = [c[0] for c in cur.description]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def executemany(cur: pyodbc.Cursor, sql: str, rows: Sequence[Sequence[Any]]) -> None:
    if not rows:
        return
    try:
        cur.fast_executemany = True
    except Exception:
        pass
    cur.executemany(sql, rows)


def new_run_id(value: Optional[str] = None) -> str:
    if value:
        return str(uuid.UUID(value))
    return str(uuid.uuid4())


def start_run(cur: pyodbc.Cursor, run_id: str, stage: str) -> None:
    cur.execute(
        """
        IF NOT EXISTS (SELECT 1 FROM graph.ac_pipeline_run WHERE run_id = ?)
        BEGIN
            INSERT INTO graph.ac_pipeline_run(run_id, status, current_stage, started_at)
            VALUES (?, 'RUNNING', ?, SYSUTCDATETIME())
        END
        ELSE
        BEGIN
            UPDATE graph.ac_pipeline_run
               SET status='RUNNING', current_stage=?, error_message=NULL
             WHERE run_id=?
        END
        """,
        run_id, run_id, stage, stage, run_id,
    )


def finish_stage(cur: pyodbc.Cursor, run_id: str, stage: str, status: str = "RUNNING") -> None:
    cur.execute(
        "UPDATE graph.ac_pipeline_run SET status=?, current_stage=?, updated_at=SYSUTCDATETIME() WHERE run_id=?",
        status, stage, run_id,
    )


def fail_run(conn: pyodbc.Connection, run_id: str, stage: str, exc: Exception) -> None:
    try:
        cur = conn.cursor()
        cur.execute(
            "UPDATE graph.ac_pipeline_run SET status='FAILED', current_stage=?, error_message=?, updated_at=SYSUTCDATETIME() WHERE run_id=?",
            stage, str(exc)[:3900], run_id,
        )
        conn.commit()
    except Exception:
        pass


def print_count(label: str, value: Any) -> None:
    print(f"{label}: {value}", flush=True)
