"""Read-only production inventory used before and after a controlled migration."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from core.database import resolve_sslmode
from scripts.config_loader import load_database_config


TRACKED_TABLES = (
    "customers", "items", "documents", "document_lines", "payments",
    "client_requests", "auth_sessions", "invoice_revisions", "suppliers",
    "purchases", "supplier_payments", "bank_statements", "archive_files",
)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--secrets-file", required=True, type=Path)
    args = parser.parse_args()
    config = load_database_config(args.secrets_file)
    with psycopg.connect(
        config.url, sslmode=resolve_sslmode(config.url), connect_timeout=8
    ) as conn:
        version = int(
            conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()[0]
        )
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        }
        counts = {
            table: int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            for table in TRACKED_TABLES
            if table in tables
        }
        totals = (
            conn.execute(
                """
                SELECT COALESCE(SUM(total), 0), COALESCE(SUM(paid_amount), 0)
                FROM documents WHERE doc_type = 'FACTURE' AND status != 'Annulée'
                """
            ).fetchone()
            if "documents" in tables
            else (0, 0)
        )
    print(
        json.dumps(
            {
                "schema_version": version,
                "counts": counts,
                "invoice_total": str(totals[0]),
                "paid_total": str(totals[1]),
            },
            ensure_ascii=False,
            sort_keys=True,
        )
    )


if __name__ == "__main__":
    main()
