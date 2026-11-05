"""Opt-in tests for the dedicated chill-point-dev PostgreSQL database.

Run only after configuring .streamlit/secrets.toml:
    $env:RUN_POSTGRES_TESTS = "1"
    python -m unittest tests.test_postgres_integration -v

All inserted records are explicitly marked as fictitious test data.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

import psycopg
from psycopg.rows import dict_row

from core import database


@unittest.skipUnless(os.environ.get("RUN_POSTGRES_TESTS") == "1", "PostgreSQL tests not enabled")
class PostgresIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if database.get_backend_name() != "postgres":
            raise RuntimeError("RUN_POSTGRES_TESTS exige [database].backend = 'postgres'.")
        database.init_db()

    def fake_customer(self) -> tuple[int, str]:
        token = uuid.uuid4().hex[:12].upper()
        code = f"TEST-{token}"
        customer_id = database.add_customer(
            {
                "code": code,
                "name": f"Client fictif intégration {token}",
                "email": f"test-{token.lower()}@example.test",
            }
        )
        return customer_id, code

    def test_auth_session_revocation(self):
        fingerprint = uuid.uuid4().hex + uuid.uuid4().hex
        now = datetime.now(timezone.utc).replace(microsecond=0)
        database.create_auth_session(fingerprint, now + timedelta(minutes=10))
        self.assertTrue(database.is_auth_session_active(fingerprint, now))
        database.revoke_auth_session(fingerprint)
        self.assertFalse(database.is_auth_session_active(fingerprint, now))

    def test_settings_update_and_invoice_use_postgres_types(self):
        url = database._postgres_url()
        sslmode = "verify-full" if "sslmode=verify-full" in url.lower() else "require"
        with psycopg.connect(
            url,
            sslmode=sslmode,
            connect_timeout=8,
            row_factory=dict_row,
        ) as raw:
            adapter = database._ConnectionAdapter(raw, "postgres")

            @contextmanager
            def isolated_connection():
                yield adapter

            try:
                with patch("core.database.connection", isolated_connection):
                    database.update_settings(
                        {
                            "name": "Société fictive intégration",
                            "currency": "MAD",
                            "default_vat": 20.0,
                            "show_prices_on_delivery_note": 0,
                        }
                    )
                    saved = database.get_settings()
                    self.assertEqual(saved["name"], "Société fictive intégration")
                    self.assertIs(saved["show_prices_on_delivery_note"], False)

                    database.update_settings({"show_prices_on_delivery_note": True})
                    self.assertIs(
                        database.get_settings()["show_prices_on_delivery_note"],
                        True,
                    )

                    customer_id, _ = self.fake_customer()
                    document_id, _ = database.create_document(
                        doc_type="FACTURE",
                        customer_id=customer_id,
                        issue_date=date(2095, 1, 10),
                        due_date=date(2095, 2, 10),
                        status="Brouillon",
                        currency=saved["currency"],
                        lines=[
                            {
                                "description": "Prestation fictive paramètres",
                                "quantity": Decimal("1"),
                                "unit_price": Decimal("100"),
                                "vat_rate": saved["default_vat"],
                            }
                        ],
                    )
                    document = database.get_document(document_id)
                    self.assertEqual(document["total"], Decimal("120.00"))

            finally:
                raw.rollback()

    def test_customer_update_delete_and_dependency_protection(self):
        url = database._postgres_url()
        sslmode = "verify-full" if "sslmode=verify-full" in url.lower() else "require"
        with psycopg.connect(
            url,
            sslmode=sslmode,
            connect_timeout=8,
            row_factory=dict_row,
        ) as raw:
            adapter = database._ConnectionAdapter(raw, "postgres")

            @contextmanager
            def isolated_connection():
                yield adapter

            try:
                with patch("core.database.connection", isolated_connection):
                    control_id, _ = self.fake_customer()
                    customer_id, _ = self.fake_customer()
                    database.update_customer(
                        customer_id,
                        {
                            "name": "Client fictif PostgreSQL modifié",
                            "kind": "Entreprise",
                            "email": "modified-postgres@example.test",
                            "code": f"UPDATED-{uuid.uuid4().hex[:10].upper()}",
                        },
                    )
                    updated = database.get_customer(customer_id)
                    self.assertEqual(updated["id"], customer_id)
                    self.assertEqual(updated["email"], "modified-postgres@example.test")

                    database.delete_customer(customer_id)
                    self.assertIsNone(database.get_customer(customer_id))

                    protected_id, _ = self.fake_customer()
                    document_id, _ = database.create_document(
                        doc_type="FACTURE",
                        customer_id=protected_id,
                        issue_date=date(2094, 1, 10),
                        due_date=None,
                        status="Envoyée",
                        currency="MAD",
                        lines=[
                            {
                                "description": "Facture fictive protection client",
                                "quantity": 1,
                                "unit_price": 100,
                            }
                        ],
                    )
                    database.record_payment(
                        document_id,
                        date(2094, 1, 11),
                        Decimal("10"),
                        "Test",
                    )
                    with self.assertRaises(database.CustomerInUseError):
                        database.delete_customer(protected_id)

                    self.assertIsNotNone(database.get_customer(protected_id))
                    self.assertEqual(
                        database.get_document(document_id)["customer_id"],
                        protected_id,
                    )
                    self.assertIsNotNone(database.get_customer(control_id))
            finally:
                raw.rollback()

    def test_invoice_update_archive_and_protections(self):
        url = database._postgres_url()
        sslmode = "verify-full" if "sslmode=verify-full" in url.lower() else "require"
        with psycopg.connect(
            url,
            sslmode=sslmode,
            connect_timeout=8,
            row_factory=dict_row,
        ) as raw:
            adapter = database._ConnectionAdapter(raw, "postgres")

            @contextmanager
            def isolated_connection():
                yield adapter

            try:
                with patch("core.database.connection", isolated_connection):
                    first_customer, _ = self.fake_customer()
                    second_customer, _ = self.fake_customer()
                    invoice_id, invoice_number = database.create_document(
                        doc_type="FACTURE",
                        customer_id=first_customer,
                        issue_date=date(2093, 4, 10),
                        due_date=date(2093, 5, 10),
                        status="Brouillon",
                        currency="MAD",
                        lines=[
                            {
                                "description": "Facture fictive modification PostgreSQL",
                                "quantity": Decimal("1"),
                                "unit_price": Decimal("100"),
                                "vat_rate": Decimal("20"),
                            }
                        ],
                    )
                    database.update_invoice(
                        invoice_id,
                        customer_id=second_customer,
                        issue_date=date(2093, 4, 11),
                        due_date=date(2093, 5, 11),
                        currency="EUR",
                        lines=[
                            {
                                "description": "Prestation fictive modifiée PostgreSQL",
                                "quantity": Decimal("2"),
                                "unit": "heure",
                                "unit_price": Decimal("100"),
                                "discount_rate": Decimal("10"),
                                "vat_rate": Decimal("20"),
                            }
                        ],
                        notes="Note fictive modifiée",
                        terms="Conditions fictives modifiées",
                    )
                    updated = database.get_document(invoice_id)
                    self.assertEqual(updated["id"], invoice_id)
                    self.assertEqual(updated["number"], invoice_number)
                    self.assertEqual(updated["customer_id"], second_customer)
                    self.assertEqual(updated["subtotal"], Decimal("180.00"))
                    self.assertEqual(updated["tax_total"], Decimal("36.00"))
                    self.assertEqual(updated["total"], Decimal("216.00"))

                    database.archive_invoice(invoice_id)
                    archived = database.get_document(invoice_id)
                    self.assertEqual(archived["status"], "Annulée")
                    self.assertEqual(archived["number"], invoice_number)
                    self.assertEqual(len(archived["lines"]), 1)
                    self.assertNotIn(
                        invoice_id,
                        [
                            row["id"]
                            for row in database.list_documents(include_archived=False)
                        ],
                    )

                    paid_id, _ = database.create_document(
                        doc_type="FACTURE",
                        customer_id=first_customer,
                        issue_date=date(2093, 4, 12),
                        due_date=None,
                        status="Brouillon",
                        currency="MAD",
                        lines=[
                            {
                                "description": "Facture fictive payée PostgreSQL",
                                "quantity": Decimal("1"),
                                "unit_price": Decimal("100"),
                            }
                        ],
                    )
                    database.record_payment(
                        paid_id,
                        date(2093, 4, 12),
                        Decimal("10"),
                        "Test",
                    )
                    with self.assertRaises(database.InvoiceModificationError):
                        database.update_invoice(
                            paid_id,
                            customer_id=second_customer,
                            issue_date=date(2093, 4, 13),
                            due_date=None,
                            currency="MAD",
                            lines=[
                                {
                                    "description": "Modification refusée",
                                    "quantity": 1,
                                    "unit_price": 1,
                                }
                            ],
                        )
                    with self.assertRaises(database.InvoiceArchiveError):
                        database.archive_invoice(paid_id)
                    self.assertEqual(len(database.get_document(paid_id)["payments"]), 1)

                    linked_id, _ = database.create_document(
                        doc_type="FACTURE",
                        customer_id=first_customer,
                        issue_date=date(2093, 4, 14),
                        due_date=None,
                        status="Envoyée",
                        currency="MAD",
                        lines=[
                            {
                                "description": "Facture fictive liée PostgreSQL",
                                "quantity": 1,
                                "unit_price": 50,
                            }
                        ],
                    )
                    with self.assertRaises(ValueError):
                        database.update_document_status(linked_id, "Brouillon")
                    delivery_note_id, _ = database.convert_document(linked_id, "BL")
                    with self.assertRaises(database.InvoiceArchiveError):
                        database.archive_invoice(linked_id)
                    self.assertEqual(
                        database.get_document(delivery_note_id)["source_document_id"],
                        linked_id,
                    )
            finally:
                raw.rollback()

    def test_workflow_and_new_process_persistence(self):
        customer_id, code = self.fake_customer()
        document_id, _ = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2098, 1, 10),
            due_date=date(2098, 2, 10),
            status="Envoyée",
            currency="MAD",
            lines=[
                {
                    "description": "Prestation fictive",
                    "quantity": Decimal("1.25"),
                    "unit_price": Decimal("99.99"),
                    "discount_rate": Decimal("5"),
                    "vat_rate": Decimal("20"),
                }
            ],
        )
        database.record_payment(document_id, date(2098, 1, 11), Decimal("20.00"), "Test")
        document = database.get_document(document_id)
        self.assertEqual(document["paid_amount"], Decimal("20.00"))

        code_literal = repr(code)
        program = (
            "from core.database import list_customers; "
            f"rows=list_customers({code_literal}); "
            "raise SystemExit(0 if len(rows)==1 else 2)"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", program],
            cwd=os.getcwd(),
            env=os.environ.copy(),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_concurrent_numbering_is_unique(self):
        customer_id, _ = self.fake_customer()
        barrier = threading.Barrier(8)

        def create_one(index: int) -> str:
            barrier.wait()
            return database.create_document(
                doc_type="FACTURE",
                customer_id=customer_id,
                issue_date=date(2099, 1, index + 1),
                due_date=None,
                status="Brouillon",
                currency="MAD",
                lines=[{"description": "Test fictif", "quantity": 1, "unit_price": 10}],
            )[1]

        with ThreadPoolExecutor(max_workers=8) as executor:
            numbers = list(executor.map(create_one, range(8)))
        self.assertEqual(len(numbers), len(set(numbers)))
        sequences = sorted(int(number.rsplit("/", 1)[1]) for number in numbers)
        self.assertEqual(sequences, list(range(sequences[0], sequences[0] + 8)))

    def test_concurrent_conversion_creates_one_target(self):
        customer_id, _ = self.fake_customer()
        source_id, _ = database.create_document(
            doc_type="DEVIS",
            customer_id=customer_id,
            issue_date=date(2097, 1, 1),
            due_date=None,
            status="Accepté",
            currency="MAD",
            lines=[{"description": "Test fictif", "quantity": 1, "unit_price": 100}],
        )
        barrier = threading.Barrier(6)

        def convert(_: int) -> tuple[int, str]:
            barrier.wait()
            return database.convert_document(source_id, "FACTURE")

        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(convert, range(6)))
        self.assertEqual(len({result[0] for result in results}), 1)
        self.assertEqual(len({result[1] for result in results}), 1)

    def test_concurrent_payments_cannot_overpay(self):
        customer_id, _ = self.fake_customer()
        document_id, _ = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2096, 1, 1),
            due_date=None,
            status="Envoyée",
            currency="MAD",
            lines=[
                {
                    "description": "Test fictif",
                    "quantity": 1,
                    "unit_price": 100,
                    "vat_rate": 20,
                }
            ],
        )
        barrier = threading.Barrier(2)

        def pay(_: int) -> str:
            barrier.wait()
            try:
                database.record_payment(document_id, date(2096, 1, 2), Decimal("80"), "Test")
                return "accepted"
            except ValueError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(pay, range(2)))
        self.assertEqual(sorted(outcomes), ["accepted", "rejected"])
        self.assertEqual(database.get_document(document_id)["paid_amount"], Decimal("80.00"))


if __name__ == "__main__":
    unittest.main()
