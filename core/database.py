from __future__ import annotations

import sqlite3
import os
import logging
import json
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping
from urllib.parse import parse_qs, unquote, urlsplit
import ipaddress
import mimetypes
import uuid

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

try:
    import psycopg
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool, PoolTimeout
except ImportError:  # SQLite remains usable without the optional PostgreSQL driver.
    psycopg = None
    dict_row = None
    ConnectionPool = None
    PoolTimeout = Exception

from core.formatting import DOCUMENT_PATTERNS, STATUS_OPTIONS
from core.storage import (
    ArchiveStorageError,
    delete_archive_bytes,
    get_archive_bytes,
    put_archive_bytes,
)


ROOT_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = ROOT_DIR / "data"
DB_PATH = DATA_DIR / "gestion.db"
POSTGRES_SCHEMA_VERSION = 5
LOGGER = logging.getLogger(__name__)
_ACTIVE_POOLS: set[Any] = set()


class DatabaseError(RuntimeError):
    """Base class for sanitized persistence errors exposed to the application."""


class DatabaseConfigurationError(DatabaseError):
    pass


class DatabaseUnavailableError(DatabaseError):
    pass


class DatabaseSchemaError(DatabaseError):
    pass


class DatabaseIntegrityError(DatabaseError):
    pass


class DuplicateValueError(DatabaseIntegrityError):
    pass


class CustomerInUseError(DatabaseIntegrityError):
    pass


class InvoiceModificationError(DatabaseIntegrityError):
    pass


class InvoiceArchiveError(DatabaseIntegrityError):
    pass


class SupplierInUseError(DatabaseIntegrityError):
    pass


def _secret_database_section() -> Mapping[str, Any]:
    try:
        section = st.secrets.get("database", {})
    except (StreamlitSecretNotFoundError, FileNotFoundError):
        return {}
    return section if isinstance(section, Mapping) else {}


def is_local_postgres_host(host: str) -> bool:
    """Return True only for loopback, RFC1918 private, or internal service hosts."""
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return False
    if normalized in {"localhost", "postgres", "db"} or normalized.endswith((".local", ".internal")):
        return True
    if "." not in normalized:
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private


def resolve_sslmode(url: str) -> str:
    """Enforce TLS for remote PostgreSQL hosts while allowing explicit local Docker overrides."""
    parsed = urlsplit(url)
    query = parse_qs(parsed.query, keep_blank_values=True)
    raw_sslmodes = [value.strip().lower() for value in query.get("sslmode", []) if value.strip()]
    if not raw_sslmodes:
        return "require"
    if len(set(raw_sslmodes)) > 1:
        raise DatabaseConfigurationError("Paramètres sslmode PostgreSQL contradictoires.")
    sslmode = raw_sslmodes[-1]
    if sslmode in {"require", "verify-ca", "verify-full"}:
        return sslmode
    if sslmode in {"disable", "allow", "prefer"}:
        if is_local_postgres_host(parsed.hostname or ""):
            return sslmode
        raise DatabaseConfigurationError(
            "Le mode TLS (sslmode=require minimum) est obligatoire pour une base PostgreSQL distante."
        )
    raise DatabaseConfigurationError("Paramètre sslmode PostgreSQL invalide.")


def get_backend_name() -> str:
    env_backend = os.environ.get("DB_BACKEND")
    if env_backend is not None and env_backend.strip():
        backend = env_backend.strip().lower()
    else:
        section = _secret_database_section()
        backend = str(section.get("backend", "sqlite")).strip().lower()
    if backend not in {"sqlite", "postgres"}:
        raise DatabaseConfigurationError("DB_BACKEND doit valoir 'sqlite' ou 'postgres'.")
    return backend


def _postgres_url() -> str:
    env_url = os.environ.get("DATABASE_URL")
    env_ref = os.environ.get("DB_PROJECT_REF")
    section = {} if (env_url is not None and env_ref is not None) else _secret_database_section()
    url = (env_url if env_url is not None else str(section.get("url", ""))).strip()
    expected_project_ref = (
        env_ref if env_ref is not None else str(section.get("project_ref", ""))
    ).strip()
    if url:
        if "://" not in url:
            raise DatabaseConfigurationError("L'URI PostgreSQL est invalide.")
        authority = url.split("://", 1)[1].split("/", 1)[0]
        if authority.count("@") != 1:
            raise DatabaseConfigurationError(
                "L'URI PostgreSQL contient un caractère réservé non encodé dans les identifiants."
            )
        resolve_sslmode(url)
        if expected_project_ref:
            parsed = urlsplit(url)
            username = unquote(parsed.username or "")
            host = parsed.hostname or ""
            if not (
                username.endswith(f".{expected_project_ref}")
                or f".{expected_project_ref}." in host
            ):
                raise DatabaseConfigurationError(
                    "L'URI PostgreSQL ne correspond pas au Project ref configuré."
                )
    return url


@lru_cache(maxsize=2)
def _postgres_pool(url: str):
    if psycopg is None or ConnectionPool is None:
        raise DatabaseConfigurationError(
            "Le pilote PostgreSQL n'est pas installé. Installez les dépendances du projet."
        )
    sslmode = resolve_sslmode(url)
    pool = ConnectionPool(
        conninfo=url,
        min_size=0,
        max_size=3,
        open=True,
        timeout=8,
        max_lifetime=300,
        kwargs={
            "autocommit": False,
            "connect_timeout": 8,
            "row_factory": dict_row,
            "application_name": "chill-point-services",
            "sslmode": sslmode,
        },
    )
    _ACTIVE_POOLS.add(pool)
    return pool


def reset_database_runtime() -> None:
    """Close cached PostgreSQL pools; primarily useful for isolated tests."""
    for pool in list(_ACTIVE_POOLS):
        pool.close()
    _ACTIVE_POOLS.clear()
    _postgres_pool.cache_clear()


def _postgres_query(query: str) -> str:
    # All SQL in this module uses question marks exclusively as DB-API placeholders.
    return query.replace("?", "%s")


def _sqlite_value(value: Any) -> Any:
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return value.isoformat(timespec="seconds")
    if isinstance(value, bool):
        return int(value)
    return value


class _ConnectionAdapter:
    def __init__(self, raw: Any, backend: str) -> None:
        self.raw = raw
        self.backend = backend

    def execute(self, query: str, params: Iterable[Any] = ()):
        sql = _postgres_query(query) if self.backend == "postgres" else query
        values = tuple(params)
        if self.backend == "sqlite":
            values = tuple(_sqlite_value(value) for value in values)
        try:
            return self.raw.execute(sql, values)
        except sqlite3.IntegrityError as error:
            if "UNIQUE constraint failed" in str(error):
                raise DuplicateValueError("Une valeur unique existe déjà.") from error
            raise DatabaseIntegrityError("La contrainte de données SQLite a été refusée.") from error
        except Exception as error:
            if psycopg is not None and isinstance(error, psycopg.errors.UniqueViolation):
                raise DuplicateValueError("Une valeur unique existe déjà.") from error
            if psycopg is not None and isinstance(error, psycopg.IntegrityError):
                raise DatabaseIntegrityError("La contrainte de données PostgreSQL a été refusée.") from error
            raise

    def executemany(self, query: str, params: Iterable[Iterable[Any]]):
        sql = _postgres_query(query) if self.backend == "postgres" else query
        values = [tuple(row) for row in params]
        if self.backend == "sqlite":
            values = [tuple(_sqlite_value(value) for value in row) for row in values]
            return self.raw.executemany(sql, values)
        with self.raw.cursor() as cursor:
            cursor.executemany(sql, values)

    def executescript(self, script: str):
        if self.backend != "sqlite":
            raise DatabaseSchemaError("Les scripts SQLite ne peuvent pas être exécutés sur PostgreSQL.")
        return self.raw.executescript(script)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _decimal(value: Any) -> Decimal:
    text = str(value if value is not None else "").strip()
    if not text or text.casefold() in {"nan", "none", "<na>"}:
        return Decimal("0")
    return Decimal(text)


def _round(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _ensure_column(conn: _ConnectionAdapter, table: str, name: str, definition: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if name not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


@contextmanager
def connection():
    backend = get_backend_name()
    if backend == "sqlite":
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        raw = sqlite3.connect(DB_PATH, timeout=15)
        raw.row_factory = sqlite3.Row
        raw.execute("PRAGMA foreign_keys = ON")
        raw.execute("PRAGMA journal_mode = WAL")
        adapter = _ConnectionAdapter(raw, backend)
        try:
            yield adapter
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()
        return

    url = _postgres_url()
    if not url:
        raise DatabaseConfigurationError(
            "La connexion PostgreSQL est sélectionnée, mais aucune URI n'est configurée."
        )
    try:
        pool = _postgres_pool(url)
        with pool.connection() as raw:
            with raw.transaction():
                yield _ConnectionAdapter(raw, backend)
    except DatabaseError:
        raise
    except (PoolTimeout, psycopg.OperationalError) as error:
        LOGGER.error("PostgreSQL indisponible (%s).", type(error).__name__)
        raise DatabaseUnavailableError(
            "La base PostgreSQL est momentanément indisponible. Aucun enregistrement n'a été effectué."
        ) from error


def init_db() -> None:
    if get_backend_name() == "postgres":
        with connection() as conn:
            marker = conn.execute(
                "SELECT to_regclass('public.schema_migrations') AS relation_name"
            ).fetchone()
            if not marker or marker["relation_name"] is None:
                raise DatabaseSchemaError(
                    "Le schéma PostgreSQL n'est pas initialisé. Exécutez scripts/migrate_postgres.py."
                )
            version = conn.execute(
                "SELECT COALESCE(MAX(version), 0) AS version FROM schema_migrations"
            ).fetchone()["version"]
            if int(version) != POSTGRES_SCHEMA_VERSION:
                raise DatabaseSchemaError(
                    f"Version du schéma PostgreSQL incompatible: {version}; "
                    f"version attendue: {POSTGRES_SCHEMA_VERSION}."
                )
        return

    with connection() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS company_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                name TEXT NOT NULL,
                slogan TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                tax_id TEXT NOT NULL DEFAULT '',
                registration TEXT NOT NULL DEFAULT '',
                currency TEXT NOT NULL DEFAULT 'EUR',
                default_vat REAL NOT NULL DEFAULT 20,
                bank_details TEXT NOT NULL DEFAULT '',
                document_footer TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS customers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT UNIQUE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'Entreprise',
                contact_name TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                tax_id TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                sku TEXT UNIQUE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'Service',
                description TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT 'unité',
                unit_price REAL NOT NULL DEFAULT 0,
                vat_rate REAL NOT NULL DEFAULT 0,
                stock_quantity REAL NOT NULL DEFAULT 0,
                track_stock INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sequences (
                doc_type TEXT NOT NULL,
                year INTEGER NOT NULL,
                last_value INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (doc_type, year)
            );

            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_type TEXT NOT NULL,
                number TEXT NOT NULL UNIQUE,
                customer_id INTEGER NOT NULL,
                issue_date TEXT NOT NULL,
                due_date TEXT,
                status TEXT NOT NULL,
                notes TEXT NOT NULL DEFAULT '',
                terms TEXT NOT NULL DEFAULT '',
                subtotal REAL NOT NULL DEFAULT 0,
                tax_total REAL NOT NULL DEFAULT 0,
                total REAL NOT NULL DEFAULT 0,
                paid_amount REAL NOT NULL DEFAULT 0,
                currency TEXT NOT NULL,
                price_input_mode TEXT NOT NULL DEFAULT 'HT',
                source_document_id INTEGER,
                created_at TEXT NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES customers(id),
                FOREIGN KEY (source_document_id) REFERENCES documents(id)
            );

            CREATE TABLE IF NOT EXISTS document_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL,
                item_id INTEGER,
                description TEXT NOT NULL,
                quantity REAL NOT NULL,
                unit TEXT NOT NULL DEFAULT 'unité',
                unit_price REAL NOT NULL,
                line_type TEXT NOT NULL DEFAULT 'CLASSIC',
                input_amount REAL,
                discount_rate REAL NOT NULL DEFAULT 0,
                vat_rate REAL NOT NULL DEFAULT 0,
                line_subtotal REAL NOT NULL,
                line_tax REAL NOT NULL,
                line_total REAL NOT NULL,
                FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE,
                FOREIGN KEY (item_id) REFERENCES items(id)
            );

            CREATE TABLE IF NOT EXISTS payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL,
                payment_date TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                method TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS client_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL,
                company_name TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                request_type TEXT NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                message TEXT NOT NULL,
                preferred_contact TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'Nouvelle',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS auth_sessions (
                session_id_hash TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                revoked_at TEXT,
                CHECK (length(session_id_hash) = 64),
                CHECK (expires_at > created_at)
            );

            CREATE TABLE IF NOT EXISTS invoice_revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                document_id INTEGER NOT NULL,
                revision_no INTEGER NOT NULL,
                changed_at TEXT NOT NULL,
                changed_by TEXT NOT NULL,
                change_reason TEXT NOT NULL,
                snapshot TEXT NOT NULL,
                pdf_bytes BLOB NOT NULL,
                UNIQUE (document_id, revision_no),
                FOREIGN KEY (document_id) REFERENCES documents(id)
            );

            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                phone TEXT NOT NULL DEFAULT '',
                email TEXT NOT NULL DEFAULT '',
                address TEXT NOT NULL DEFAULT '',
                ice TEXT NOT NULL DEFAULT '',
                if_number TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                supplier_id INTEGER NOT NULL,
                purchase_date TEXT NOT NULL,
                invoice_reference TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL,
                subtotal REAL NOT NULL,
                tax_total REAL NOT NULL,
                total REAL NOT NULL,
                payment_method TEXT NOT NULL DEFAULT '',
                due_date TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (supplier_id) REFERENCES suppliers(id)
            );

            CREATE TABLE IF NOT EXISTS supplier_payments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id INTEGER NOT NULL,
                payment_date TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                method TEXT NOT NULL,
                reference TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                cheque_status TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (purchase_id) REFERENCES purchases(id) ON DELETE CASCADE
            );

            CREATE TABLE IF NOT EXISTS bank_statements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                bank_name TEXT NOT NULL,
                account_name TEXT NOT NULL,
                statement_month INTEGER NOT NULL,
                statement_year INTEGER NOT NULL,
                comment TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                UNIQUE (bank_name, account_name, statement_month, statement_year)
            );

            CREATE TABLE IF NOT EXISTS archive_files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                purchase_id INTEGER,
                supplier_payment_id INTEGER,
                bank_statement_id INTEGER,
                document_type TEXT NOT NULL,
                original_name TEXT NOT NULL,
                stored_name TEXT NOT NULL UNIQUE,
                mime_type TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (purchase_id) REFERENCES purchases(id) ON DELETE CASCADE,
                FOREIGN KEY (supplier_payment_id) REFERENCES supplier_payments(id) ON DELETE CASCADE,
                FOREIGN KEY (bank_statement_id) REFERENCES bank_statements(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_documents_type_date
                ON documents(doc_type, issue_date);
            CREATE INDEX IF NOT EXISTS idx_documents_customer
                ON documents(customer_id);
            CREATE INDEX IF NOT EXISTS idx_payments_document
                ON payments(document_id);
            CREATE INDEX IF NOT EXISTS idx_client_requests_status_date
                ON client_requests(status, created_at);
            CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry
                ON auth_sessions(expires_at);
            CREATE INDEX IF NOT EXISTS idx_invoice_revisions_document
                ON invoice_revisions(document_id, revision_no);
            CREATE INDEX IF NOT EXISTS idx_purchases_supplier_date
                ON purchases(supplier_id, purchase_date);
            CREATE INDEX IF NOT EXISTS idx_supplier_payments_purchase
                ON supplier_payments(purchase_id, payment_date);
            CREATE INDEX IF NOT EXISTS idx_archive_files_purchase
                ON archive_files(purchase_id);
            """
        )
        for name, definition in {
            "fiscal_id": "TEXT NOT NULL DEFAULT ''",
            "rc": "TEXT NOT NULL DEFAULT ''",
            "patente": "TEXT NOT NULL DEFAULT ''",
            "cnss": "TEXT NOT NULL DEFAULT ''",
            "rib": "TEXT NOT NULL DEFAULT ''",
            "swift": "TEXT NOT NULL DEFAULT ''",
            "logo_path": "TEXT NOT NULL DEFAULT 'assets/logo-moderne-final.png'",
            "show_prices_on_delivery_note": "INTEGER NOT NULL DEFAULT 1",
        }.items():
            _ensure_column(conn, "company_settings", name, definition)
        _ensure_column(conn, "documents", "price_input_mode", "TEXT NOT NULL DEFAULT 'HT'")
        _ensure_column(conn, "document_lines", "line_type", "TEXT NOT NULL DEFAULT 'CLASSIC'")
        _ensure_column(conn, "document_lines", "input_amount", "REAL")
        conn.execute("UPDATE document_lines SET input_amount = unit_price WHERE input_amount IS NULL")
        conn.execute(
            """
            INSERT OR IGNORE INTO company_settings
                (id, name, slogan, currency, default_vat, document_footer)
            VALUES
                (1, 'CHILL POINT SERVICES', 'Services et vente de biens', 'MAD', 20,
                 'Merci pour votre confiance.')
            """
        )


def _rows(query: str, params: Iterable[Any] = ()) -> list[dict[str, Any]]:
    with connection() as conn:
        return [dict(row) for row in conn.execute(query, tuple(params)).fetchall()]


def _insert_id(conn: _ConnectionAdapter, query: str, params: Iterable[Any]) -> int:
    if conn.backend == "postgres":
        row = conn.execute(f"{query.rstrip()} RETURNING id", tuple(params)).fetchone()
        return int(row["id"])
    cursor = conn.execute(query, tuple(params))
    return int(cursor.lastrowid)


def create_auth_session(session_id_hash: str, expires_at: datetime) -> None:
    """Register only a one-way session identifier fingerprint server-side."""
    now = datetime.now(timezone.utc)
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO auth_sessions
                (session_id_hash, created_at, expires_at, revoked_at)
            VALUES (?, ?, ?, NULL)
            """,
            (session_id_hash, now, expires_at),
        )


def is_auth_session_active(session_id_hash: str, now: datetime | None = None) -> bool:
    checked_at = now or datetime.now(timezone.utc)
    with connection() as conn:
        row = conn.execute(
            """
            SELECT 1 AS active
            FROM auth_sessions
            WHERE session_id_hash = ?
              AND revoked_at IS NULL
              AND expires_at > ?
            """,
            (session_id_hash, checked_at),
        ).fetchone()
    return row is not None


def revoke_auth_session(session_id_hash: str) -> None:
    with connection() as conn:
        conn.execute(
            """
            UPDATE auth_sessions
            SET revoked_at = ?
            WHERE session_id_hash = ? AND revoked_at IS NULL
            """,
            (datetime.now(timezone.utc), session_id_hash),
        )


def get_settings() -> dict[str, Any]:
    with connection() as conn:
        row = conn.execute("SELECT * FROM company_settings WHERE id = 1").fetchone()
        return dict(row)


def update_settings(values: dict[str, Any]) -> None:
    allowed = {
        "name",
        "slogan",
        "address",
        "phone",
        "email",
        "tax_id",
        "registration",
        "fiscal_id",
        "rc",
        "patente",
        "cnss",
        "rib",
        "swift",
        "logo_path",
        "show_prices_on_delivery_note",
        "currency",
        "default_vat",
        "bank_details",
        "document_footer",
    }
    clean = {key: values[key] for key in allowed if key in values}
    if not clean:
        return
    if "show_prices_on_delivery_note" in clean:
        clean["show_prices_on_delivery_note"] = bool(
            clean["show_prices_on_delivery_note"]
        )
    assignments = ", ".join(f"{key} = ?" for key in clean)
    with connection() as conn:
        conn.execute(
            f"UPDATE company_settings SET {assignments} WHERE id = 1",
            tuple(clean.values()),
        )


CLIENT_REQUEST_TYPES = [
    "Prestation de services",
    "Achat ou fourniture de produits",
    "Livraison ou logistique",
    "Demande sur mesure",
    "Autre besoin",
]
CLIENT_REQUEST_CONTACT_OPTIONS = ["E-mail", "Téléphone", "WhatsApp"]
CLIENT_REQUEST_STATUSES = ["Nouvelle", "Contactée", "En cours", "Traitée", "Archivée"]


def add_client_request(values: dict[str, Any]) -> int:
    full_name = str(values.get("full_name", "")).strip()
    email = str(values.get("email", "")).strip().casefold()
    phone = str(values.get("phone", "")).strip()
    request_type = str(values.get("request_type", "")).strip()
    company_name = str(values.get("company_name", "")).strip()
    subject = str(values.get("subject", "")).strip()
    message = str(values.get("message", "")).strip()
    preferred_contact = str(values.get("preferred_contact", "")).strip()

    if not full_name or request_type not in CLIENT_REQUEST_TYPES or len(message) < 20:
        raise ValueError("La demande est incomplète.")
    if not email and not phone:
        raise ValueError("Une adresse e-mail ou un téléphone est obligatoire.")
    if preferred_contact and preferred_contact not in CLIENT_REQUEST_CONTACT_OPTIONS:
        raise ValueError("Le moyen de contact est invalide.")
    if (
        len(full_name) > 160
        or len(company_name) > 180
        or len(email) > 180
        or len(phone) > 40
        or len(subject) > 200
    ):
        raise ValueError("Certaines coordonnées sont trop longues.")
    if len(message) > 5000:
        raise ValueError("La description de la demande est trop longue.")

    now = _now()
    recent_limit = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat(timespec="seconds")
    with connection() as conn:
        if conn.backend == "postgres":
            contact_key = f"{email}|{phone}"
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtext(?))",
                (contact_key,),
            )
        recent = conn.execute(
            """
            SELECT id FROM client_requests
            WHERE created_at >= ?
              AND ((? <> '' AND lower(email) = ?) OR (? <> '' AND phone = ?))
            LIMIT 1
            """,
            (recent_limit, email, email, phone, phone),
        ).fetchone()
        if recent:
            raise ValueError(
                "Une demande avec ces coordonnées vient déjà d’être envoyée. "
                "Veuillez patienter quelques minutes."
            )
        request_id = _insert_id(
            conn,
            """
            INSERT INTO client_requests
                (full_name, company_name, email, phone, request_type, subject,
                 message, preferred_contact, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Nouvelle', ?, ?)
            """,
            (
                full_name,
                company_name,
                email,
                phone,
                request_type,
                subject,
                message,
                preferred_contact,
                now,
                now,
            ),
        )
        return request_id


def list_client_requests(status: str | None = None) -> list[dict[str, Any]]:
    if status and status in CLIENT_REQUEST_STATUSES:
        return _rows(
            "SELECT * FROM client_requests WHERE status = ? ORDER BY created_at DESC",
            (status,),
        )
    return _rows("SELECT * FROM client_requests ORDER BY created_at DESC")


def get_client_request(request_id: int) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT * FROM client_requests WHERE id = ?",
            (request_id,),
        ).fetchone()
        return dict(row) if row else None


def update_client_request_status(request_id: int, status: str) -> None:
    if status not in CLIENT_REQUEST_STATUSES:
        raise ValueError("Statut de demande invalide.")
    with connection() as conn:
        conn.execute(
            "UPDATE client_requests SET status = ?, updated_at = ? WHERE id = ?",
            (status, _now(), request_id),
        )


def add_customer(values: dict[str, Any]) -> int:
    with connection() as conn:
        customer_id = _insert_id(
            conn,
            """
            INSERT INTO customers
                (code, name, kind, contact_name, email, phone, address, tax_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                values.get("code") or None,
                values["name"].strip(),
                values.get("kind", "Entreprise"),
                values.get("contact_name", "").strip(),
                values.get("email", "").strip(),
                values.get("phone", "").strip(),
                values.get("address", "").strip(),
                values.get("tax_id", "").strip(),
                _now(),
            ),
        )
        if not values.get("code"):
            conn.execute(
                "UPDATE customers SET code = ? WHERE id = ?",
                (f"CLI-{customer_id:04d}", customer_id),
            )
        return customer_id


def get_customer(customer_id: int) -> dict[str, Any] | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT * FROM customers WHERE id = ?",
            (customer_id,),
        ).fetchone()
        return dict(row) if row else None


def update_customer(customer_id: int, values: dict[str, Any]) -> None:
    name = str(values.get("name", "")).strip()
    kind = str(values.get("kind", "Entreprise")).strip()
    if not name:
        raise ValueError("Le nom du client est obligatoire.")
    if kind not in {"Entreprise", "Particulier"}:
        raise ValueError("Le type de client est invalide.")

    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        current = conn.execute(
            f"SELECT code FROM customers WHERE id = ?{lock}",
            (customer_id,),
        ).fetchone()
        if current is None:
            raise ValueError("Client introuvable.")
        current_code = current["code"] if conn.backend == "postgres" else current[0]
        code = str(values.get("code") or current_code or "").strip() or None
        conn.execute(
            """
            UPDATE customers
            SET code = ?, name = ?, kind = ?, contact_name = ?, email = ?,
                phone = ?, address = ?, tax_id = ?
            WHERE id = ?
            """,
            (
                code,
                name,
                kind,
                str(values.get("contact_name", "")).strip(),
                str(values.get("email", "")).strip(),
                str(values.get("phone", "")).strip(),
                str(values.get("address", "")).strip(),
                str(values.get("tax_id", "")).strip(),
                customer_id,
            ),
        )


def delete_customer(customer_id: int) -> None:
    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        customer = conn.execute(
            f"SELECT id FROM customers WHERE id = ?{lock}",
            (customer_id,),
        ).fetchone()
        if customer is None:
            raise ValueError("Client introuvable.")

        dependencies = dict(
            conn.execute(
                """
                SELECT COUNT(DISTINCT d.id) AS document_count,
                       COUNT(DISTINCT CASE WHEN d.doc_type = 'FACTURE' THEN d.id END)
                           AS invoice_count,
                       COUNT(DISTINCT CASE WHEN d.doc_type IN ('DEVIS', 'PROFORMA') THEN d.id END)
                           AS quote_count,
                       COUNT(DISTINCT p.id) AS payment_count
                FROM documents d
                LEFT JOIN payments p ON p.document_id = d.id
                WHERE d.customer_id = ?
                """,
                (customer_id,),
            ).fetchone()
        )
        if int(dependencies["document_count"]):
            raise CustomerInUseError(
                "Suppression impossible : ce client possède "
                f"{dependencies['document_count']} document(s), dont "
                f"{dependencies['invoice_count']} facture(s), "
                f"{dependencies['quote_count']} devis/proforma et "
                f"{dependencies['payment_count']} paiement(s). "
                "Aucun document associé n'a été supprimé."
            )
        conn.execute("DELETE FROM customers WHERE id = ?", (customer_id,))


def list_customers(search: str = "", active_only: bool = True) -> list[dict[str, Any]]:
    postgres = get_backend_name() == "postgres"
    clauses = []
    params: list[Any] = []
    if active_only:
        clauses.append("active = TRUE" if postgres else "active = 1")
    if search.strip():
        operator = "ILIKE" if postgres else "LIKE"
        clauses.append(
            f"(name {operator} ? OR code {operator} ? OR email {operator} ? OR phone {operator} ?)"
        )
        term = f"%{search.strip()}%"
        params.extend([term, term, term, term])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    order = "lower(name), name" if postgres else "name COLLATE NOCASE"
    return _rows(f"SELECT * FROM customers {where} ORDER BY {order}", params)


def add_item(values: dict[str, Any]) -> int:
    with connection() as conn:
        item_id = _insert_id(
            conn,
            """
            INSERT INTO items
                (sku, name, kind, description, unit, unit_price, vat_rate,
                 stock_quantity, track_stock, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                values.get("sku") or None,
                values["name"].strip(),
                values.get("kind", "Service"),
                values.get("description", "").strip(),
                values.get("unit", "unité"),
                _decimal(values.get("unit_price", 0)),
                _decimal(values.get("vat_rate", 0)),
                _decimal(values.get("stock_quantity", 0)),
                bool(values.get("track_stock", False)),
                _now(),
            ),
        )
        if not values.get("sku"):
            prefix = "SRV" if values.get("kind") == "Service" else "ART"
            conn.execute(
                "UPDATE items SET sku = ? WHERE id = ?", (f"{prefix}-{item_id:04d}", item_id)
            )
        return item_id


def list_items(search: str = "", active_only: bool = True) -> list[dict[str, Any]]:
    postgres = get_backend_name() == "postgres"
    clauses = []
    params: list[Any] = []
    if active_only:
        clauses.append("active = TRUE" if postgres else "active = 1")
    if search.strip():
        operator = "ILIKE" if postgres else "LIKE"
        clauses.append(f"(name {operator} ? OR sku {operator} ? OR description {operator} ?)")
        term = f"%{search.strip()}%"
        params.extend([term, term, term])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    order = "lower(name), name" if postgres else "name COLLATE NOCASE"
    return _rows(f"SELECT * FROM items {where} ORDER BY {order}", params)


def _next_number(conn: _ConnectionAdapter, doc_type: str, year: int) -> str:
    pattern = DOCUMENT_PATTERNS[doc_type]
    sequence_year = year if "{year}" in pattern else 0
    if conn.backend == "postgres":
        row = conn.execute(
            """
            INSERT INTO sequences (doc_type, year, last_value)
            VALUES (?, ?, 1)
            ON CONFLICT (doc_type, year) DO UPDATE
            SET last_value = sequences.last_value + 1
            RETURNING last_value
            """,
            (doc_type, sequence_year),
        ).fetchone()
        return pattern.format(year=year, seq=int(row["last_value"]))

    conn.execute(
        "INSERT OR IGNORE INTO sequences (doc_type, year, last_value) VALUES (?, ?, 0)",
        (doc_type, sequence_year),
    )
    conn.execute(
        "UPDATE sequences SET last_value = last_value + 1 WHERE doc_type = ? AND year = ?",
        (doc_type, sequence_year),
    )
    sequence = conn.execute(
        "SELECT last_value FROM sequences WHERE doc_type = ? AND year = ?",
        (doc_type, sequence_year),
    ).fetchone()[0]
    return pattern.format(year=year, seq=sequence)


def calculate_lines(
    lines: Iterable[dict[str, Any]],
    price_input_mode: str = "HT",
) -> tuple[list[dict[str, Any]], Decimal, Decimal, Decimal]:
    price_input_mode = price_input_mode.upper().strip()
    if price_input_mode not in {"HT", "TTC"}:
        raise ValueError("Le mode de saisie doit être HT ou TTC.")
    calculated: list[dict[str, Any]] = []
    subtotal = Decimal("0")
    tax_total = Decimal("0")
    for line in lines:
        description = str(line.get("description", "")).strip()
        line_type = str(line.get("line_type") or "CLASSIC").upper().strip()
        if line_type not in {"CLASSIC", "FLAT", "DESCRIPTION"}:
            raise ValueError("Type de ligne invalide.")
        quantity = _decimal(line.get("quantity")) if line_type == "CLASSIC" else Decimal("0")
        if price_input_mode == "TTC" and line.get("input_amount") is not None:
            raw_input_amount = line.get("input_amount")
        elif line.get("unit_price") is not None:
            raw_input_amount = line.get("unit_price")
        else:
            raw_input_amount = line.get("input_amount")
        input_amount = _decimal(raw_input_amount)
        discount = _decimal(line.get("discount_rate"))
        vat = _decimal(line.get("vat_rate"))
        if not description:
            continue
        if line_type == "CLASSIC" and quantity <= 0:
            raise ValueError("La quantité est obligatoire pour une prestation classique.")
        if input_amount < 0:
            raise ValueError("Le montant ne peut pas être négatif.")
        if discount < 0 or discount > 100:
            raise ValueError("La remise doit être comprise entre 0 et 100 %.")
        if vat < 0 or vat > 100:
            raise ValueError("Le taux de TVA doit être compris entre 0 et 100 %.")
        multiplier = quantity if line_type == "CLASSIC" else Decimal("1")
        if line_type == "DESCRIPTION":
            unit_price = Decimal("0")
            line_subtotal = line_tax = line_total = Decimal("0")
            input_amount = Decimal("0")
            discount = Decimal("0")
            vat = Decimal("0")
        elif price_input_mode == "TTC":
            gross_total = _round(
                multiplier * input_amount * (Decimal("1") - discount / Decimal("100"))
            )
            divisor = Decimal("1") + vat / Decimal("100")
            line_subtotal = _round(gross_total / divisor)
            line_tax = gross_total - line_subtotal
            line_total = gross_total
            unit_price = _round(input_amount / divisor)
        else:
            unit_price = input_amount
            base = multiplier * unit_price * (Decimal("1") - discount / Decimal("100"))
            line_subtotal = _round(base)
            line_tax = _round(line_subtotal * vat / Decimal("100"))
            line_total = line_subtotal + line_tax
        calculated.append(
            {
                "id": _optional_line_id(line.get("id")),
                "item_id": _optional_line_id(line.get("item_id")),
                "description": description,
                "quantity": quantity,
                "unit": str(line.get("unit") or "unité") if line_type == "CLASSIC" else "",
                "unit_price": unit_price,
                "line_type": line_type,
                "input_amount": input_amount,
                "discount_rate": discount,
                "vat_rate": vat,
                "line_subtotal": line_subtotal,
                "line_tax": line_tax,
                "line_total": line_total,
            }
        )
        subtotal += line_subtotal
        tax_total += line_tax
    return calculated, subtotal, tax_total, subtotal + tax_total


def _optional_line_id(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.casefold() in {"nan", "none", "<na>"}:
        return None
    try:
        decimal_value = Decimal(text)
        line_id = int(decimal_value)
    except (ValueError, TypeError, ArithmeticError) as error:
        raise ValueError("Identifiant de ligne de facture invalide.") from error
    if line_id <= 0 or decimal_value != line_id:
        raise ValueError("Identifiant de ligne de facture invalide.")
    return line_id


def _line_values(line: Mapping[str, Any]) -> tuple[Any, ...]:
    return (
        line.get("item_id") or None,
        str(line.get("description") or ""),
        _decimal(line.get("quantity")),
        str(line.get("unit") or "unité"),
        _decimal(line.get("unit_price")),
        str(line.get("line_type") or "CLASSIC"),
        _decimal(line.get("input_amount")),
        _decimal(line.get("discount_rate")),
        _decimal(line.get("vat_rate")),
        _decimal(line.get("line_subtotal")),
        _decimal(line.get("line_tax")),
        _decimal(line.get("line_total")),
    )


def _sync_postgres_document_lines(
    conn: _ConnectionAdapter,
    document_id: int,
    previous_lines: Iterable[Mapping[str, Any]],
    calculated: Iterable[Mapping[str, Any]],
) -> None:
    existing = {int(line["id"]): line for line in previous_lines}
    submitted_ids: set[int] = set()
    new_lines: list[Mapping[str, Any]] = []

    for line in calculated:
        line_id = line.get("id")
        if line_id is None:
            new_lines.append(line)
            continue
        line_id = int(line_id)
        if line_id not in existing:
            raise DatabaseIntegrityError(
                "Une ligne ne correspond pas à la facture en cours de modification."
            )
        if line_id in submitted_ids:
            raise DatabaseIntegrityError("Une ligne de facture est présente plusieurs fois.")
        submitted_ids.add(line_id)
        if _line_values(existing[line_id]) != _line_values(line):
            conn.execute(
                """
                UPDATE document_lines
                SET item_id = ?, description = ?, quantity = ?, unit = ?, unit_price = ?,
                    line_type = ?, input_amount = ?, discount_rate = ?, vat_rate = ?, line_subtotal = ?, line_tax = ?,
                    line_total = ?
                WHERE id = ? AND document_id = ?
                """,
                (*_line_values(line), line_id, document_id),
            )

    removed_ids = sorted(set(existing) - submitted_ids)
    if removed_ids:
        conn.executemany(
            "DELETE FROM document_lines WHERE id = ? AND document_id = ?",
            [(line_id, document_id) for line_id in removed_ids],
        )
    if new_lines:
        conn.executemany(
            """
            INSERT INTO document_lines
                (document_id, item_id, description, quantity, unit, unit_price,
                 line_type, input_amount, discount_rate, vat_rate, line_subtotal, line_tax, line_total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [(document_id, *_line_values(line)) for line in new_lines],
        )


def create_document(
    *,
    doc_type: str,
    customer_id: int,
    issue_date: date | str,
    due_date: date | str | None,
    status: str,
    currency: str,
    lines: Iterable[dict[str, Any]],
    notes: str = "",
    terms: str = "",
    source_document_id: int | None = None,
    price_input_mode: str = "HT",
) -> tuple[int, str]:
    if doc_type not in DOCUMENT_PATTERNS:
        raise ValueError("Type de document inconnu.")
    if status not in STATUS_OPTIONS[doc_type]:
        raise ValueError("Statut de document invalide.")
    issue_iso = issue_date.isoformat() if isinstance(issue_date, date) else str(issue_date)
    due_iso = due_date.isoformat() if isinstance(due_date, date) else (str(due_date) if due_date else None)
    price_input_mode = price_input_mode.upper().strip()
    calculated, subtotal, tax_total, total = calculate_lines(lines, price_input_mode)
    if not calculated:
        raise ValueError("Ajoutez au moins une ligne valide au document.")

    with connection() as conn:
        number = _next_number(conn, doc_type, int(issue_iso[:4]))
        document_id = _insert_id(
            conn,
            """
            INSERT INTO documents
                (doc_type, number, customer_id, issue_date, due_date, status, notes,
                 terms, subtotal, tax_total, total, currency, price_input_mode,
                 source_document_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_type,
                number,
                customer_id,
                issue_iso,
                due_iso,
                status,
                notes.strip(),
                terms.strip(),
                subtotal,
                tax_total,
                total,
                currency,
                price_input_mode,
                source_document_id,
                _now(),
            ),
        )
        conn.executemany(
            """
            INSERT INTO document_lines
                (document_id, item_id, description, quantity, unit, unit_price,
                 line_type, input_amount, discount_rate, vat_rate, line_subtotal, line_tax, line_total)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    document_id,
                    line["item_id"],
                    line["description"],
                    line["quantity"],
                    line["unit"],
                    line["unit_price"],
                    line["line_type"],
                    line["input_amount"],
                    line["discount_rate"],
                    line["vat_rate"],
                    line["line_subtotal"],
                    line["line_tax"],
                    line["line_total"],
                )
                for line in calculated
            ],
        )
        return document_id, number


def list_documents(
    search: str = "",
    doc_type: str | None = None,
    status: str | None = None,
    include_archived: bool = True,
) -> list[dict[str, Any]]:
    postgres = get_backend_name() == "postgres"
    clauses: list[str] = []
    params: list[Any] = []
    if search.strip():
        operator = "ILIKE" if postgres else "LIKE"
        clauses.append(f"(d.number {operator} ? OR c.name {operator} ?)")
        term = f"%{search.strip()}%"
        params.extend([term, term])
    if doc_type:
        clauses.append("d.doc_type = ?")
        params.append(doc_type)
    if status:
        clauses.append("d.status = ?")
        params.append(status)
    if not include_archived:
        clauses.append("NOT (d.doc_type = 'FACTURE' AND d.status = 'Annulée')")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        f"""
        SELECT d.*, c.name AS customer_name,
               ROUND(d.total - d.paid_amount, 2) AS balance
        FROM documents d
        JOIN customers c ON c.id = d.customer_id
        {where}
        ORDER BY d.issue_date DESC, d.id DESC
        """,
        params,
    )


def _get_document_with_connection(
    conn: _ConnectionAdapter, document_id: int
) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT d.*, c.name AS customer_name, c.contact_name, c.email AS customer_email,
               c.phone AS customer_phone, c.address AS customer_address,
               c.tax_id AS customer_tax_id,
               ROUND(d.total - d.paid_amount, 2) AS balance
        FROM documents d
        JOIN customers c ON c.id = d.customer_id
        WHERE d.id = ?
        """,
        (document_id,),
    ).fetchone()
    if row is None:
        raise ValueError("Document introuvable.")
    document = dict(row)
    document["lines"] = [
        dict(line)
        for line in conn.execute(
            "SELECT * FROM document_lines WHERE document_id = ? ORDER BY id",
            (document_id,),
        ).fetchall()
    ]
    document["payments"] = [
        dict(payment)
        for payment in conn.execute(
            "SELECT * FROM payments WHERE document_id = ? ORDER BY payment_date DESC, id DESC",
            (document_id,),
        ).fetchall()
    ]
    return document


def get_document(document_id: int) -> dict[str, Any]:
    with connection() as conn:
        return _get_document_with_connection(conn, document_id)


def update_document(
    document_id: int,
    *,
    customer_id: int,
    issue_date: date | str,
    due_date: date | str | None,
    currency: str,
    lines: Iterable[dict[str, Any]],
    notes: str = "",
    terms: str = "",
    change_reason: str = "",
    changed_by: str = "admin",
    price_input_mode: str = "HT",
) -> None:
    issue_iso = issue_date.isoformat() if isinstance(issue_date, date) else str(issue_date)
    due_iso = due_date.isoformat() if isinstance(due_date, date) else (str(due_date) if due_date else None)
    price_input_mode = price_input_mode.upper().strip()
    calculated, subtotal, tax_total, total = calculate_lines(lines, price_input_mode)
    if not calculated:
        raise ValueError("Ajoutez au moins une ligne valide au document.")
    reason = change_reason.strip()
    actor = changed_by.strip() or "admin"
    if not reason:
        raise ValueError("Le motif de modification est obligatoire.")

    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        row = conn.execute(
            f"""
            SELECT doc_type, status, paid_amount,
                   (SELECT COUNT(*) FROM payments WHERE document_id = documents.id)
                       AS payment_count,
                   (SELECT COALESCE(SUM(amount), 0) FROM payments
                    WHERE document_id = documents.id) AS payment_total
            FROM documents
            WHERE id = ?{lock}
            """,
            (document_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Document introuvable.")
        document_row = dict(row)

        paid_amount = _round(_decimal(document_row["paid_amount"]))
        payment_total = _round(_decimal(document_row["payment_total"]))
        if paid_amount != payment_total:
            raise DatabaseIntegrityError(
                "Le total des paiements ne correspond pas au montant encaissé du document."
            )
        if total < payment_total:
            raise InvoiceModificationError(
                "Modification impossible : le nouveau total TTC est inférieur aux paiements déjà encaissés. "
                "Aucun paiement n'a été modifié."
            )

        new_status = str(document_row["status"])
        if document_row["doc_type"] == "FACTURE" and new_status != "Annulée":
            if payment_total > 0 and payment_total == total:
                new_status = "Payée"
            elif payment_total > 0:
                new_status = "Partiellement payée"

        previous_document = _get_document_with_connection(conn, document_id)
        company_row = conn.execute("SELECT * FROM company_settings WHERE id = 1").fetchone()
        if company_row is None:
            raise DatabaseIntegrityError("Les paramètres société sont introuvables.")
        from core.pdf_export import build_document_pdf

        previous_pdf = build_document_pdf(previous_document, dict(company_row))
        snapshot = json.dumps(previous_document, ensure_ascii=False, sort_keys=True, default=str)
        revision_row = conn.execute(
            """
            SELECT COALESCE(MAX(revision_no), 0) + 1 AS next_revision
            FROM invoice_revisions WHERE document_id = ?
            """,
            (document_id,),
        ).fetchone()
        revision_no = int(dict(revision_row)["next_revision"])
        snapshot_placeholder = "CAST(? AS JSONB)" if conn.backend == "postgres" else "?"
        conn.execute(
            f"""
            INSERT INTO invoice_revisions
                (document_id, revision_no, changed_at, changed_by, change_reason,
                 snapshot, pdf_bytes)
            VALUES (?, ?, ?, ?, ?, {snapshot_placeholder}, ?)
            """,
            (document_id, revision_no, _now(), actor, reason, snapshot, previous_pdf),
        )

        conn.execute(
            """
            UPDATE documents
            SET customer_id = ?, issue_date = ?, due_date = ?, notes = ?, terms = ?,
                subtotal = ?, tax_total = ?, total = ?, paid_amount = ?, status = ?,
                currency = ?, price_input_mode = ?
            WHERE id = ?
            """,
            (
                customer_id,
                issue_iso,
                due_iso,
                notes.strip(),
                terms.strip(),
                subtotal,
                tax_total,
                total,
                payment_total,
                new_status,
                currency,
                price_input_mode,
                document_id,
            ),
        )
        if conn.backend == "postgres":
            _sync_postgres_document_lines(
                conn,
                document_id,
                previous_document["lines"],
                calculated,
            )
        else:
            conn.execute("DELETE FROM document_lines WHERE document_id = ?", (document_id,))
            conn.executemany(
                """
                INSERT INTO document_lines
                    (document_id, item_id, description, quantity, unit, unit_price,
                     line_type, input_amount, discount_rate, vat_rate, line_subtotal, line_tax, line_total)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [(document_id, *_line_values(line)) for line in calculated],
            )


def list_document_revisions(document_id: int) -> list[dict[str, Any]]:
    return _rows(
        """
        SELECT id, revision_no, changed_at, changed_by, change_reason
        FROM invoice_revisions
        WHERE document_id = ?
        ORDER BY revision_no DESC
        """,
        (document_id,),
    )


def get_document_revision_pdf(revision_id: int, document_id: int) -> bytes:
    with connection() as conn:
        row = conn.execute(
            """
            SELECT pdf_bytes FROM invoice_revisions
            WHERE id = ? AND document_id = ?
            """,
            (revision_id, document_id),
        ).fetchone()
        if row is None:
            raise ValueError("Version de document introuvable.")
        return bytes(dict(row)["pdf_bytes"])


# Compatibilité des appels existants.
update_invoice = update_document
list_invoice_revisions = list_document_revisions
get_invoice_revision_pdf = get_document_revision_pdf


def archive_invoice(document_id: int) -> None:
    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        row = conn.execute(
            f"""
            SELECT doc_type, status, paid_amount,
                   (SELECT COUNT(*) FROM payments WHERE document_id = documents.id)
                       AS payment_count,
                   (SELECT COUNT(*) FROM documents linked WHERE linked.source_document_id = documents.id)
                       AS linked_document_count
            FROM documents
            WHERE id = ?{lock}
            """,
            (document_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Facture introuvable.")
        invoice = dict(row)
        if invoice["doc_type"] != "FACTURE":
            raise InvoiceArchiveError("Seules les factures peuvent être retirées ici.")
        if invoice["status"] == "Annulée":
            return
        if int(invoice["payment_count"]) or _decimal(invoice["paid_amount"]) > 0:
            raise InvoiceArchiveError(
                "Suppression impossible : cette facture possède un paiement. "
                "Aucun paiement n'a été modifié ou supprimé."
            )
        if int(invoice["linked_document_count"]):
            raise InvoiceArchiveError(
                "Suppression impossible : un document est lié à cette facture. "
                "Aucun document associé n'a été modifié ou supprimé."
            )
        conn.execute(
            "UPDATE documents SET status = 'Annulée' WHERE id = ?",
            (document_id,),
        )


def update_document_status(document_id: int, status: str) -> None:
    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        document = conn.execute(
            f"SELECT doc_type, status FROM documents WHERE id = ?{lock}",
            (document_id,),
        ).fetchone()
        if document is None:
            raise ValueError("Document introuvable.")
        current = dict(document)
        doc_type = current["doc_type"]
        if status not in STATUS_OPTIONS[doc_type]:
            raise ValueError("Statut invalide.")
        if (
            doc_type == "FACTURE"
            and current["status"] != "Brouillon"
            and status == "Brouillon"
        ):
            raise ValueError(
                "Une facture qui a quitté le statut Brouillon ne peut pas redevenir modifiable."
            )
        conn.execute("UPDATE documents SET status = ? WHERE id = ?", (status, document_id))


def convert_document(source_id: int, target_type: str) -> tuple[int, str]:
    source = get_document(source_id)
    allowed = {"DEVIS": "FACTURE", "PROFORMA": "FACTURE", "FACTURE": "BL"}
    if allowed.get(source["doc_type"]) != target_type:
        raise ValueError("Cette conversion n'est pas autorisée.")
    if existing := find_conversion(source_id, target_type):
        return int(existing["id"]), str(existing["number"])
    today = date.today()
    due = today + timedelta(days=30) if target_type == "FACTURE" else None
    status = "Brouillon"
    try:
        return create_document(
            doc_type=target_type,
            customer_id=int(source["customer_id"]),
            issue_date=today,
            due_date=due,
            status=status,
            currency=source["currency"],
            lines=source["lines"],
            notes=source["notes"],
            terms=source["terms"],
            source_document_id=source_id,
            price_input_mode=source.get("price_input_mode") or "HT",
        )
    except DuplicateValueError:
        existing = find_conversion(source_id, target_type)
        if existing:
            return int(existing["id"]), str(existing["number"])
        raise


def find_conversion(source_id: int, target_type: str) -> dict[str, Any] | None:
    results = _rows(
        "SELECT id, number FROM documents WHERE source_document_id = ? AND doc_type = ? LIMIT 1",
        (source_id, target_type),
    )
    return results[0] if results else None


def record_payment(
    document_id: int,
    payment_date: date | str,
    amount: float,
    method: str,
    reference: str = "",
    notes: str = "",
) -> int:
    amount_decimal = _round(_decimal(amount))
    if amount_decimal <= 0:
        raise ValueError("Le montant doit être supérieur à zéro.")
    payment_iso = payment_date.isoformat() if isinstance(payment_date, date) else str(payment_date)
    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        row = conn.execute(
            f"SELECT doc_type, total FROM documents WHERE id = ?{lock}",
            (document_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Document introuvable.")
        document = dict(row)
        if document["doc_type"] != "FACTURE":
            raise ValueError("Un paiement doit être rattaché à une facture.")
        paid_row = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS paid FROM payments WHERE document_id = ?",
            (document_id,),
        ).fetchone()
        paid_before = _decimal(dict(paid_row)["paid"])
        remaining = _round(_decimal(document["total"]) - paid_before)
        if amount_decimal > remaining:
            raise ValueError("Le paiement dépasse le solde de la facture.")

        payment_id = _insert_id(
            conn,
            """
            INSERT INTO payments
                (document_id, payment_date, amount, method, reference, notes, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (document_id, payment_iso, amount_decimal, method, reference.strip(), notes.strip(), _now()),
        )
        paid = paid_before + amount_decimal
        status = "Payée" if paid == _round(_decimal(document["total"])) else "Partiellement payée"
        conn.execute(
            "UPDATE documents SET paid_amount = ?, status = ? WHERE id = ?",
            (_round(paid), status, document_id),
        )
        return payment_id


def list_payments() -> list[dict[str, Any]]:
    return _rows(
        """
        SELECT p.*, d.number AS document_number, d.currency, c.name AS customer_name
        FROM payments p
        JOIN documents d ON d.id = p.document_id
        JOIN customers c ON c.id = d.customer_id
        ORDER BY p.payment_date DESC, p.id DESC
        """
    )


def add_supplier(values: Mapping[str, Any]) -> int:
    name = str(values.get("name") or "").strip()
    if not name:
        raise ValueError("Le nom du fournisseur est obligatoire.")
    with connection() as conn:
        return _insert_id(
            conn,
            """
            INSERT INTO suppliers (name, phone, email, address, ice, if_number, active, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                name,
                str(values.get("phone") or "").strip(),
                str(values.get("email") or "").strip(),
                str(values.get("address") or "").strip(),
                str(values.get("ice") or "").strip(),
                str(values.get("if_number") or "").strip(),
                bool(values.get("active", True)),
                _now(),
            ),
        )


def update_supplier(supplier_id: int, values: Mapping[str, Any]) -> None:
    name = str(values.get("name") or "").strip()
    if not name:
        raise ValueError("Le nom du fournisseur est obligatoire.")
    with connection() as conn:
        result = conn.execute(
            """
            UPDATE suppliers SET name = ?, phone = ?, email = ?, address = ?, ice = ?,
                if_number = ?, active = ? WHERE id = ?
            """,
            (
                name,
                str(values.get("phone") or "").strip(),
                str(values.get("email") or "").strip(),
                str(values.get("address") or "").strip(),
                str(values.get("ice") or "").strip(),
                str(values.get("if_number") or "").strip(),
                bool(values.get("active", True)),
                supplier_id,
            ),
        )
        if result.rowcount == 0:
            raise ValueError("Fournisseur introuvable.")


def list_suppliers(search: str = "", active_only: bool = True) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if active_only:
        clauses.append("s.active = ?")
        params.append(True)
    if search.strip():
        operator = "ILIKE" if get_backend_name() == "postgres" else "LIKE"
        clauses.append(f"(s.name {operator} ? OR s.email {operator} ? OR s.phone {operator} ?)")
        term = f"%{search.strip()}%"
        params.extend([term, term, term])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        f"""
        SELECT s.*, COUNT(DISTINCT p.id) AS purchase_count,
               COALESCE(SUM(p.total), 0) AS purchase_total
        FROM suppliers s
        LEFT JOIN purchases p ON p.supplier_id = s.id
        {where}
        GROUP BY s.id
        ORDER BY s.name
        """,
        params,
    )


def delete_supplier(supplier_id: int) -> None:
    with connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS count FROM purchases WHERE supplier_id = ?", (supplier_id,)
        ).fetchone()["count"]
        if int(count):
            raise SupplierInUseError(
                "Suppression impossible : ce fournisseur possède un historique d'achats."
            )
        result = conn.execute("DELETE FROM suppliers WHERE id = ?", (supplier_id,))
        if result.rowcount == 0:
            raise ValueError("Fournisseur introuvable.")


def _purchase_status(total: Any, paid: Any, due_date: Any, today: date | None = None) -> str:
    total_amount = _round(_decimal(total))
    paid_amount = _round(_decimal(paid))
    if paid_amount >= total_amount:
        return "Payé"
    current_day = today or date.today()
    if due_date:
        due = due_date if isinstance(due_date, date) else date.fromisoformat(str(due_date)[:10])
        if due < current_day:
            return "En retard"
    return "Partiellement payé" if paid_amount > 0 else "Non payé"


def _purchase_amounts(values: Mapping[str, Any]) -> tuple[Decimal, Decimal, Decimal]:
    subtotal = _round(_decimal(values.get("subtotal")))
    tax_total = _round(_decimal(values.get("tax_total")))
    total = _round(_decimal(values.get("total")))
    if min(subtotal, tax_total, total) < 0:
        raise ValueError("Les montants d'achat ne peuvent pas être négatifs.")
    if total != subtotal + tax_total:
        raise ValueError("Le total TTC doit être égal au montant HT augmenté de la TVA.")
    return subtotal, tax_total, total


def create_purchase(values: Mapping[str, Any]) -> int:
    description = str(values.get("description") or "").strip()
    if not description:
        raise ValueError("La description de l'achat est obligatoire.")
    subtotal, tax_total, total = _purchase_amounts(values)
    purchase_date = values.get("purchase_date") or date.today()
    due_date = values.get("due_date")
    with connection() as conn:
        return _insert_id(
            conn,
            """
            INSERT INTO purchases
                (supplier_id, purchase_date, invoice_reference, description, subtotal,
                 tax_total, total, payment_method, due_date, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(values["supplier_id"]),
                purchase_date.isoformat() if isinstance(purchase_date, date) else str(purchase_date),
                str(values.get("invoice_reference") or "").strip(),
                description,
                subtotal,
                tax_total,
                total,
                str(values.get("payment_method") or "").strip(),
                due_date.isoformat() if isinstance(due_date, date) else (str(due_date) if due_date else None),
                _now(),
            ),
        )


def update_purchase(purchase_id: int, values: Mapping[str, Any]) -> None:
    description = str(values.get("description") or "").strip()
    if not description:
        raise ValueError("La description de l'achat est obligatoire.")
    subtotal, tax_total, total = _purchase_amounts(values)
    purchase_date = values.get("purchase_date") or date.today()
    due_date = values.get("due_date")
    with connection() as conn:
        committed = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS amount FROM supplier_payments WHERE purchase_id = ?",
            (purchase_id,),
        ).fetchone()["amount"]
        if total < _round(_decimal(committed)):
            raise ValueError("Le nouveau total est inférieur aux paiements fournisseurs enregistrés.")
        result = conn.execute(
            """
            UPDATE purchases SET supplier_id = ?, purchase_date = ?, invoice_reference = ?,
                description = ?, subtotal = ?, tax_total = ?, total = ?, payment_method = ?,
                due_date = ? WHERE id = ?
            """,
            (
                int(values["supplier_id"]),
                purchase_date.isoformat() if isinstance(purchase_date, date) else str(purchase_date),
                str(values.get("invoice_reference") or "").strip(),
                description,
                subtotal,
                tax_total,
                total,
                str(values.get("payment_method") or "").strip(),
                due_date.isoformat() if isinstance(due_date, date) else (str(due_date) if due_date else None),
                purchase_id,
            ),
        )
        if result.rowcount == 0:
            raise ValueError("Achat introuvable.")


def list_purchases(supplier_id: int | None = None) -> list[dict[str, Any]]:
    where = "WHERE p.supplier_id = ?" if supplier_id else ""
    params = (supplier_id,) if supplier_id else ()
    rows = _rows(
        f"""
        SELECT p.*, s.name AS supplier_name,
               COALESCE(SUM(CASE
                   WHEN sp.method = 'Chèque' AND COALESCE(sp.cheque_status, '') != 'Débité' THEN 0
                   ELSE sp.amount END), 0) AS paid_amount,
               COALESCE(SUM(sp.amount), 0) AS committed_amount
        FROM purchases p
        JOIN suppliers s ON s.id = p.supplier_id
        LEFT JOIN supplier_payments sp ON sp.purchase_id = p.id
        {where}
        GROUP BY p.id, s.name
        ORDER BY p.purchase_date DESC, p.id DESC
        """,
        params,
    )
    for row in rows:
        row["balance"] = _round(_decimal(row["total"]) - _decimal(row["paid_amount"]))
        row["status"] = _purchase_status(row["total"], row["paid_amount"], row.get("due_date"))
    return rows


def get_purchase(purchase_id: int) -> dict[str, Any]:
    matches = [row for row in list_purchases() if int(row["id"]) == purchase_id]
    if not matches:
        raise ValueError("Achat introuvable.")
    purchase = matches[0]
    purchase["payments"] = _rows(
        "SELECT * FROM supplier_payments WHERE purchase_id = ? ORDER BY payment_date DESC, id DESC",
        (purchase_id,),
    )
    purchase["files"] = list_archive_files(purchase_id=purchase_id)
    return purchase


def record_supplier_payment(
    purchase_id: int,
    payment_date: date | str,
    amount: Any,
    method: str,
    reference: str = "",
    notes: str = "",
    cheque_status: str | None = None,
) -> int:
    amount_decimal = _round(_decimal(amount))
    if amount_decimal <= 0:
        raise ValueError("Le montant doit être supérieur à zéro.")
    method = method.strip()
    if method == "Chèque":
        cheque_status = cheque_status or "Émis"
        if cheque_status not in {"Émis", "Déposé", "Débité"}:
            raise ValueError("Étape de chèque invalide.")
    else:
        cheque_status = None
    with connection() as conn:
        lock = " FOR UPDATE" if conn.backend == "postgres" else ""
        purchase = conn.execute(
            f"SELECT total FROM purchases WHERE id = ?{lock}", (purchase_id,)
        ).fetchone()
        if purchase is None:
            raise ValueError("Achat introuvable.")
        committed = conn.execute(
            "SELECT COALESCE(SUM(amount), 0) AS amount FROM supplier_payments WHERE purchase_id = ?",
            (purchase_id,),
        ).fetchone()["amount"]
        if _round(_decimal(committed) + amount_decimal) > _round(_decimal(purchase["total"])):
            raise ValueError("Le paiement dépasse le montant restant de l'achat.")
        return _insert_id(
            conn,
            """
            INSERT INTO supplier_payments
                (purchase_id, payment_date, amount, method, reference, notes, cheque_status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                purchase_id,
                payment_date.isoformat() if isinstance(payment_date, date) else str(payment_date),
                amount_decimal,
                method,
                reference.strip(),
                notes.strip(),
                cheque_status,
                _now(),
            ),
        )


def update_supplier_cheque_status(payment_id: int, cheque_status: str) -> None:
    if cheque_status not in {"Émis", "Déposé", "Débité"}:
        raise ValueError("Étape de chèque invalide.")
    with connection() as conn:
        result = conn.execute(
            "UPDATE supplier_payments SET cheque_status = ? WHERE id = ? AND method = 'Chèque'",
            (cheque_status, payment_id),
        )
        if result.rowcount == 0:
            raise ValueError("Paiement par chèque introuvable.")


def supplier_dashboard_data() -> dict[str, Any]:
    purchases = list_purchases()
    today = date.today()
    upcoming_limit = today + timedelta(days=30)
    return {
        "purchase_total": sum((_decimal(row["total"]) for row in purchases), Decimal("0")),
        "paid_total": sum((_decimal(row["paid_amount"]) for row in purchases), Decimal("0")),
        "debt_total": sum((_decimal(row["balance"]) for row in purchases), Decimal("0")),
        "overdue_total": sum(
            (_decimal(row["balance"]) for row in purchases if row["status"] == "En retard"),
            Decimal("0"),
        ),
        "upcoming_total": sum(
            (
                _decimal(row["balance"])
                for row in purchases
                if row.get("due_date")
                and today <= date.fromisoformat(str(row["due_date"])[:10]) <= upcoming_limit
                and row["status"] != "Payé"
            ),
            Decimal("0"),
        ),
    }


def archive_storage_dir() -> Path:
    configured = os.environ.get("ARCHIVE_DIR", "").strip()
    root = Path(configured) if configured else DATA_DIR / "archives"
    root.mkdir(parents=True, exist_ok=True)
    return root.resolve()


def save_archive_file(
    content: bytes,
    original_name: str,
    document_type: str,
    *,
    purchase_id: int | None = None,
    supplier_payment_id: int | None = None,
    bank_statement_id: int | None = None,
    mime_type: str = "",
) -> int:
    if not content:
        raise ValueError("Le fichier est vide.")
    if len(content) > 20 * 1024 * 1024:
        raise ValueError("Le fichier dépasse la limite de 20 Mo.")
    suffix = Path(original_name).suffix.lower()
    allowed = {".pdf", ".jpg", ".jpeg", ".png"}
    if suffix not in allowed:
        raise ValueError("Formats acceptés : PDF, JPG, JPEG et PNG.")
    parents = [purchase_id, supplier_payment_id, bank_statement_id]
    if sum(value is not None for value in parents) != 1:
        raise ValueError("Le justificatif doit être rattaché à une seule opération.")
    stored_name = f"{uuid.uuid4().hex}{suffix}"
    detected_mime = mime_type or mimetypes.guess_type(original_name)[0] or "application/octet-stream"
    put_archive_bytes(archive_storage_dir(), stored_name, content, detected_mime)
    try:
        with connection() as conn:
            return _insert_id(
                conn,
                """
                INSERT INTO archive_files
                    (purchase_id, supplier_payment_id, bank_statement_id, document_type,
                     original_name, stored_name, mime_type, size_bytes, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    purchase_id,
                    supplier_payment_id,
                    bank_statement_id,
                    document_type.strip() or "Autre",
                    Path(original_name).name,
                    stored_name,
                    detected_mime,
                    len(content),
                    _now(),
                ),
            )
    except Exception:
        try:
            delete_archive_bytes(archive_storage_dir(), stored_name)
        except ArchiveStorageError:
            pass
        raise


def list_archive_files(
    search: str = "",
    document_type: str | None = None,
    supplier_id: int | None = None,
    purchase_id: int | None = None,
    created_from: date | None = None,
    created_to: date | None = None,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if search.strip():
        operator = "ILIKE" if get_backend_name() == "postgres" else "LIKE"
        clauses.append(f"(a.original_name {operator} ? OR a.document_type {operator} ?)")
        term = f"%{search.strip()}%"
        params.extend([term, term])
    if document_type:
        clauses.append("a.document_type = ?")
        params.append(document_type)
    if supplier_id:
        clauses.append("p.supplier_id = ?")
        params.append(supplier_id)
    if purchase_id:
        clauses.append("p.id = ?")
        params.append(purchase_id)
    if created_from:
        clauses.append("a.created_at >= ?")
        params.append(created_from.isoformat())
    if created_to:
        clauses.append("a.created_at < ?")
        params.append((created_to + timedelta(days=1)).isoformat())
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return _rows(
        f"""
        SELECT a.*, p.invoice_reference, p.purchase_date, s.name AS supplier_name,
               bs.bank_name, bs.account_name, bs.statement_month, bs.statement_year
        FROM archive_files a
        LEFT JOIN supplier_payments sp ON sp.id = a.supplier_payment_id
        LEFT JOIN purchases p ON p.id = COALESCE(a.purchase_id, sp.purchase_id)
        LEFT JOIN suppliers s ON s.id = p.supplier_id
        LEFT JOIN bank_statements bs ON bs.id = a.bank_statement_id
        {where}
        ORDER BY a.created_at DESC, a.id DESC
        """,
        params,
    )


def read_archive_file(file_id: int) -> tuple[dict[str, Any], bytes]:
    rows = _rows("SELECT * FROM archive_files WHERE id = ?", (file_id,))
    if not rows:
        raise ValueError("Archive introuvable.")
    metadata = rows[0]
    try:
        return metadata, get_archive_bytes(archive_storage_dir(), str(metadata["stored_name"]))
    except ArchiveStorageError as error:
        raise ValueError(str(error)) from error


def delete_archive_file(file_id: int) -> None:
    with connection() as conn:
        row = conn.execute(
            "SELECT stored_name FROM archive_files WHERE id = ?", (file_id,)
        ).fetchone()
        if row is None:
            raise ValueError("Archive introuvable.")
        conn.execute("DELETE FROM archive_files WHERE id = ?", (file_id,))
        try:
            delete_archive_bytes(archive_storage_dir(), str(row["stored_name"]))
        except ArchiveStorageError as error:
            raise ValueError(str(error)) from error


def create_bank_statement(
    bank_name: str,
    account_name: str,
    statement_month: int,
    statement_year: int,
    comment: str = "",
) -> int:
    if not bank_name.strip() or not account_name.strip():
        raise ValueError("La banque et le compte sont obligatoires.")
    if statement_month not in range(1, 13):
        raise ValueError("Mois invalide.")
    with connection() as conn:
        return _insert_id(
            conn,
            """
            INSERT INTO bank_statements
                (bank_name, account_name, statement_month, statement_year, comment, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (bank_name.strip(), account_name.strip(), statement_month, statement_year, comment.strip(), _now()),
        )


def list_bank_statements() -> list[dict[str, Any]]:
    return _rows(
        """
        SELECT bs.*, COUNT(a.id) AS file_count
        FROM bank_statements bs
        LEFT JOIN archive_files a ON a.bank_statement_id = bs.id
        GROUP BY bs.id
        ORDER BY bs.statement_year DESC, bs.statement_month DESC
        """
    )


def dashboard_data(start_date: date | None = None, end_date: date | None = None) -> dict[str, Any]:
    clauses = ["d.doc_type = 'FACTURE'", "d.status != 'Annulée'"]
    params: list[Any] = []
    if start_date:
        clauses.append("d.issue_date >= ?")
        params.append(start_date.isoformat())
    if end_date:
        clauses.append("d.issue_date <= ?")
        params.append(end_date.isoformat())
    where = " AND ".join(clauses)
    with connection() as conn:
        invoice = conn.execute(
            f"""
            SELECT COALESCE(SUM(d.total), 0) AS invoiced,
                   COALESCE(SUM(d.paid_amount), 0) AS collected,
                   COALESCE(SUM(d.total - d.paid_amount), 0) AS outstanding,
                   COUNT(*) AS invoice_count
            FROM documents d WHERE {where}
            """,
            tuple(params),
        ).fetchone()
        quote_clauses = ["doc_type = 'DEVIS'", "status IN ('Brouillon', 'Envoyé')"]
        quote_params: list[Any] = []
        if start_date:
            quote_clauses.append("issue_date >= ?")
            quote_params.append(start_date.isoformat())
        if end_date:
            quote_clauses.append("issue_date <= ?")
            quote_params.append(end_date.isoformat())
        quote = conn.execute(
            f"SELECT COALESCE(SUM(total), 0) AS pipeline, COUNT(*) AS quote_count FROM documents WHERE {' AND '.join(quote_clauses)}",
            tuple(quote_params),
        ).fetchone()
        month_expression = (
            "to_char(d.issue_date, 'YYYY-MM')"
            if conn.backend == "postgres"
            else "substr(d.issue_date, 1, 7)"
        )
        monthly = [
            dict(row)
            for row in conn.execute(
                f"""
                SELECT {month_expression} AS month,
                       ROUND(SUM(d.total), 2) AS invoiced,
                       ROUND(SUM(d.paid_amount), 2) AS collected
                FROM documents d
                WHERE {where}
                GROUP BY {month_expression}
                ORDER BY month
                """,
                tuple(params),
            ).fetchall()
        ]
    return {**dict(invoice), **dict(quote), "monthly": monthly}


def database_backup_bytes() -> bytes:
    if get_backend_name() == "postgres":
        raise ValueError(
            "Les sauvegardes PostgreSQL sont réalisées hors de l'application avec pg_dump."
        )
    if not DB_PATH.exists():
        init_db()
    backup_path = DATA_DIR / "gestion.backup.db"
    source = sqlite3.connect(DB_PATH)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
        target.commit()
    finally:
        target.close()
        source.close()
    data = backup_path.read_bytes()
    backup_path.unlink(missing_ok=True)
    return data


def seed_demo_data() -> None:
    if list_customers(active_only=False):
        raise ValueError("Des clients existent déjà. Les données de démonstration n'ont pas été ajoutées.")
    client_id = add_customer(
        {
            "name": "Entreprise Démo",
            "kind": "Entreprise",
            "contact_name": "Marie Martin",
            "email": "contact@exemple.test",
            "phone": "+33 1 00 00 00 00",
            "address": "10 avenue des Entreprises, 75000 Paris",
        }
    )
    service_id = add_item(
        {
            "name": "Prestation de conseil",
            "kind": "Service",
            "unit": "heure",
            "unit_price": 85,
            "vat_rate": 20,
        }
    )
    product_id = add_item(
        {
            "name": "Équipement standard",
            "kind": "Bien",
            "unit": "unité",
            "unit_price": 250,
            "vat_rate": 20,
            "track_stock": True,
            "stock_quantity": 12,
        }
    )
    today = date.today()
    create_document(
        doc_type="DEVIS",
        customer_id=client_id,
        issue_date=today,
        due_date=today + timedelta(days=15),
        status="Envoyé",
        currency=get_settings()["currency"],
        lines=[
            {"item_id": service_id, "description": "Prestation de conseil", "quantity": 5, "unit": "heure", "unit_price": 85, "discount_rate": 0, "vat_rate": 20},
            {"item_id": product_id, "description": "Équipement standard", "quantity": 2, "unit": "unité", "unit_price": 250, "discount_rate": 5, "vat_rate": 20},
        ],
        notes="Exemple modifiable depuis l'application.",
    )


def apply_reference_data() -> dict[str, int]:
    """Apply verified company details and reusable master data from prior documents."""
    update_settings(
        {
            "name": "CHILL POINT SERVICES",
            "slogan": "Services et vente de biens",
            "address": "IMM 43 APPT 26 RUE AGUELMANE SIDI AALI AGDAL, Rabat 20200, Maroc",
            "phone": "0662246682",
            "tax_id": "003503240000033",
            "registration": "177073",
            "fiscal_id": "65945289",
            "rc": "177073",
            "patente": "25715416",
            "cnss": "5669163",
            "rib": "007 825 0008567000000419 78",
            "swift": "BCMAMAMC",
            "bank_details": "RIB : 007 825 0008567000000419 78\nCode SWIFT : BCMAMAMC",
            "currency": "MAD",
            "default_vat": 20,
            "logo_path": "assets/logo-moderne-final.png",
            "show_prices_on_delivery_note": True,
            "document_footer": "Merci pour votre confiance.",
        }
    )
    with connection() as conn:
        floor_function = "GREATEST" if conn.backend == "postgres" else "MAX"
        for doc_type, sequence_year, floor in [
            ("DEVIS", 0, 6),
            ("FACTURE", 2026, 5),
            ("BL", 2026, 3),
        ]:
            conn.execute(
                f"""
                INSERT INTO sequences (doc_type, year, last_value) VALUES (?, ?, ?)
                ON CONFLICT(doc_type, year) DO UPDATE SET
                    last_value = {floor_function}(sequences.last_value, excluded.last_value)
                """,
                (doc_type, sequence_year, floor),
            )

    existing_customers = {row["name"].strip().upper() for row in list_customers(active_only=False)}
    added_customers = 0
    for customer in [
        {"name": "CAPLM", "kind": "Entreprise"},
        {"name": "LALLA SOUMIA", "kind": "Particulier", "address": "Rabat"},
        {"name": "FROMADEL", "kind": "Entreprise"},
    ]:
        if customer["name"].upper() not in existing_customers:
            add_customer(customer)
            added_customers += 1

    existing_items = {row["name"].strip().upper() for row in list_items(active_only=False)}
    added_items = 0
    reference_items = [
        {
            "name": "Climatiseur CIAT 9000 BTU",
            "kind": "Bien",
            "description": "Fourniture d'un climatiseur système type mural marque CIAT 9000 BTU",
            "unit": "unité",
            "unit_price": 3416.67,
            "vat_rate": 20,
        },
        {
            "name": "Climatiseur 12000 BTU",
            "kind": "Bien",
            "unit": "unité",
            "unit_price": 3833.33,
            "vat_rate": 20,
        },
        {
            "name": "Travaux de peinture",
            "kind": "Service",
            "description": "Salle de bain + 2 chambres + cheminée",
            "unit": "forfait",
            "unit_price": 14200,
            "vat_rate": 20,
        },
        {
            "name": "Maintenance d'équipements frigorifiques",
            "kind": "Service",
            "description": "Déplacement, liaison frigorifique, charge de gaz, câblage, support, réparations et contrôle de bon fonctionnement.",
            "unit": "forfait",
            "unit_price": 3000,
            "vat_rate": 20,
        },
    ]
    for item in reference_items:
        if item["name"].upper() not in existing_items:
            add_item(item)
            added_items += 1
    return {"customers": added_customers, "items": added_items}
