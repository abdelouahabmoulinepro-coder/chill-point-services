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
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch
from pathlib import Path

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from core import database
from core.pdf_export import build_document_pdf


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
        sslmode = database.resolve_sslmode(url)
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
        sslmode = database.resolve_sslmode(url)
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
        sslmode = database.resolve_sslmode(url)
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
                    def create_invoice(status: str, day: int, total: str = "100"):
                        return database.create_document(
                            doc_type="FACTURE",
                            customer_id=first_customer,
                            issue_date=date(2093, 4, day),
                            due_date=date(2093, 5, day),
                            status=status,
                            currency="MAD",
                            lines=[
                                {
                                    "description": f"Version originale fictive {status}",
                                    "quantity": Decimal("1"),
                                    "unit_price": Decimal(total),
                                }
                            ],
                        )

                    def edit_invoice(
                        invoice_id: int,
                        day: int,
                        description: str,
                        unit_price: str,
                        *,
                        quantity: str = "1",
                        discount: str = "0",
                        vat: str = "0",
                    ) -> None:
                        database.update_invoice(
                            invoice_id,
                            customer_id=second_customer,
                            issue_date=date(2093, 4, day),
                            due_date=date(2093, 5, day),
                            currency="EUR",
                            lines=[
                                {
                                    "description": description,
                                    "quantity": Decimal(quantity),
                                    "unit": "heure",
                                    "unit_price": Decimal(unit_price),
                                    "discount_rate": Decimal(discount),
                                    "vat_rate": Decimal(vat),
                                }
                            ],
                            notes="Note fictive modifiée",
                            terms="Conditions fictives modifiées",
                            change_reason=f"Test fictif {description}",
                        )

                    draft_id, draft_number = create_invoice("Brouillon", 10)
                    edit_invoice(
                        draft_id,
                        11,
                        "Brouillon fictif modifié",
                        "100",
                        quantity="2",
                        discount="10",
                        vat="20",
                    )
                    draft = database.get_document(draft_id)
                    self.assertEqual((draft["id"], draft["number"]), (draft_id, draft_number))
                    self.assertEqual(draft["customer_id"], second_customer)
                    self.assertEqual(draft["subtotal"], Decimal("180.00"))
                    self.assertEqual(draft["tax_total"], Decimal("36.00"))
                    self.assertEqual(draft["total"], Decimal("216.00"))
                    draft_revisions = database.list_invoice_revisions(draft_id)
                    self.assertEqual(len(draft_revisions), 1)
                    self.assertTrue(
                        database.get_invoice_revision_pdf(
                            int(draft_revisions[0]["id"]), draft_id
                        ).startswith(b"%PDF")
                    )
                    snapshot = raw.execute(
                        "SELECT snapshot FROM invoice_revisions WHERE document_id = %s",
                        (draft_id,),
                    ).fetchone()["snapshot"]
                    self.assertEqual(snapshot["number"], draft_number)
                    self.assertEqual(
                        snapshot["lines"][0]["description"],
                        "Version originale fictive Brouillon",
                    )

                    sent_id, sent_number = create_invoice("Envoyée", 12)
                    edit_invoice(sent_id, 13, "Envoyée fictive modifiée", "125")
                    sent = database.get_document(sent_id)
                    self.assertEqual(sent["status"], "Envoyée")
                    self.assertEqual(sent["number"], sent_number)
                    self.assertEqual(len(database.list_invoice_revisions(sent_id)), 1)

                    paid_id, paid_number = create_invoice("Envoyée", 14)
                    payment_id = database.record_payment(
                        paid_id, date(2093, 4, 14), Decimal("100"), "Test fictif"
                    )
                    self.assertEqual(database.get_document(paid_id)["status"], "Payée")
                    edit_invoice(paid_id, 15, "Payée fictive même total", "100")
                    paid_same_total = database.get_document(paid_id)
                    self.assertEqual(paid_same_total["status"], "Payée")
                    self.assertEqual(paid_same_total["number"], paid_number)
                    self.assertEqual(paid_same_total["paid_amount"], Decimal("100.00"))
                    self.assertEqual(paid_same_total["payments"][0]["id"], payment_id)

                    edit_invoice(paid_id, 16, "Payée fictive total augmenté", "150")
                    paid_increased = database.get_document(paid_id)
                    self.assertEqual(paid_increased["status"], "Partiellement payée")
                    self.assertEqual(paid_increased["paid_amount"], Decimal("100.00"))
                    self.assertEqual(len(paid_increased["payments"]), 1)
                    self.assertEqual(len(database.list_invoice_revisions(paid_id)), 2)

                    revision_count_before_refusal = len(
                        database.list_invoice_revisions(paid_id)
                    )
                    with self.assertRaises(database.InvoiceModificationError):
                        edit_invoice(paid_id, 17, "Total inférieur refusé", "99")
                    paid_after_refusal = database.get_document(paid_id)
                    self.assertEqual(paid_after_refusal["total"], Decimal("150.00"))
                    self.assertEqual(paid_after_refusal["paid_amount"], Decimal("100.00"))
                    self.assertEqual(len(paid_after_refusal["payments"]), 1)
                    self.assertEqual(
                        len(database.list_invoice_revisions(paid_id)),
                        revision_count_before_refusal,
                    )

                    cancelled_id, cancelled_number = create_invoice("Annulée", 18)
                    edit_invoice(cancelled_id, 19, "Annulée fictive modifiée", "175")
                    cancelled = database.get_document(cancelled_id)
                    self.assertEqual(cancelled["status"], "Annulée")
                    self.assertEqual(cancelled["number"], cancelled_number)
                    self.assertEqual(cancelled["total"], Decimal("175.00"))
                    self.assertEqual(len(database.list_invoice_revisions(cancelled_id)), 1)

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

    def test_invoice_line_diff_with_production_equivalent_role(self):
        url = database._postgres_url()
        sslmode = database.resolve_sslmode(url)
        with psycopg.connect(
            url,
            sslmode=sslmode,
            connect_timeout=8,
            row_factory=dict_row,
        ) as raw:
            adapter = database._ConnectionAdapter(raw, "postgres")
            role_name = f"cps_runtime_test_{uuid.uuid4().hex[:12]}"
            role_identifier = sql.Identifier(role_name)

            @contextmanager
            def transactional_connection():
                with raw.transaction():
                    yield adapter

            raw.execute("SELECT 1")  # Keep role, grants, and fictitious data rollbackable.
            try:
                with patch("core.database.connection", transactional_connection):
                    customer_id, _ = self.fake_customer()
                    invoice_id, invoice_number = database.create_document(
                        doc_type="FACTURE",
                        customer_id=customer_id,
                        issue_date=date(2092, 1, 10),
                        due_date=date(2092, 2, 10),
                        status="Envoyée",
                        currency="MAD",
                        lines=[
                            {
                                "description": "Prestation fictive originale",
                                "quantity": Decimal("1"),
                                "unit_price": Decimal("100"),
                                "vat_rate": Decimal("20"),
                            }
                        ],
                    )
                    original = database.get_document(invoice_id)
                    original_line_id = int(original["lines"][0]["id"])

                    raw.execute(
                        sql.SQL("CREATE ROLE {} NOLOGIN").format(role_identifier)
                    )
                    session_role = str(
                        raw.execute("SELECT session_user AS role_name").fetchone()["role_name"]
                    )
                    raw.execute(
                        sql.SQL("GRANT {} TO {}").format(
                            role_identifier,
                            sql.Identifier(session_role),
                        )
                    )
                    raw.execute(
                        sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(
                            role_identifier
                        )
                    )
                    raw.execute(
                        sql.SQL(
                            "GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO {}"
                        ).format(role_identifier)
                    )
                    raw.execute(
                        sql.SQL(
                            "GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}"
                        ).format(role_identifier)
                    )
                    raw.execute(
                        sql.SQL(
                            "REVOKE UPDATE, DELETE ON TABLE invoice_revisions FROM {}"
                        ).format(role_identifier)
                    )
                    raw.execute(
                        sql.SQL("SET LOCAL ROLE {}").format(role_identifier)
                    )

                    self.assertFalse(
                        raw.execute(
                            "SELECT has_table_privilege(current_user, "
                            "'public.document_lines', 'DELETE') AS allowed"
                        ).fetchone()["allowed"]
                    )
                    database.update_invoice(
                        invoice_id,
                        customer_id=customer_id,
                        issue_date=date(2092, 1, 11),
                        due_date=date(2092, 2, 11),
                        currency="MAD",
                        lines=original["lines"],
                        change_reason="Test fictif changement de date uniquement",
                    )
                    date_updated = database.get_document(invoice_id)
                    self.assertEqual(date_updated["issue_date"], date(2092, 1, 11))
                    self.assertEqual(int(date_updated["lines"][0]["id"]), original_line_id)

                    raw.execute("RESET ROLE")
                    raw.execute(
                        sql.SQL(
                            "GRANT DELETE ON TABLE public.document_lines TO {}"
                        ).format(role_identifier)
                    )
                    raw.execute(
                        sql.SQL("SET LOCAL ROLE {}").format(role_identifier)
                    )
                    expected_privileges = {
                        "documents": {"SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False},
                        "document_lines": {"SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": True},
                        "payments": {"SELECT": True, "INSERT": True, "UPDATE": True, "DELETE": False},
                        "invoice_revisions": {"SELECT": True, "INSERT": True, "UPDATE": False, "DELETE": False},
                    }
                    for table, privileges in expected_privileges.items():
                        for privilege, expected in privileges.items():
                            actual = raw.execute(
                                "SELECT has_table_privilege(current_user, %s, %s) AS allowed",
                                (f"public.{table}", privilege),
                            ).fetchone()["allowed"]
                            self.assertEqual(actual, expected, f"{table}.{privilege}")

                    database.update_invoice(
                        invoice_id,
                        customer_id=customer_id,
                        issue_date=date(2092, 1, 12),
                        due_date=date(2092, 2, 12),
                        currency="MAD",
                        lines=[
                            *date_updated["lines"],
                            {
                                "description": "Prestation fictive ajoutée",
                                "quantity": Decimal("2"),
                                "unit_price": Decimal("50"),
                                "discount_rate": Decimal("10"),
                                "vat_rate": Decimal("20"),
                            },
                        ],
                        change_reason="Test fictif ajout de prestation",
                    )
                    with_added_line = database.get_document(invoice_id)
                    self.assertEqual(len(with_added_line["lines"]), 2)
                    self.assertEqual(int(with_added_line["lines"][0]["id"]), original_line_id)
                    added_line = with_added_line["lines"][1]

                    database.update_invoice(
                        invoice_id,
                        customer_id=customer_id,
                        issue_date=date(2092, 1, 13),
                        due_date=date(2092, 2, 13),
                        currency="MAD",
                        lines=[
                            {
                                **added_line,
                                "quantity": Decimal("3"),
                                "unit_price": Decimal("80"),
                                "discount_rate": Decimal("25"),
                                "vat_rate": Decimal("20"),
                            }
                        ],
                        change_reason="Test fictif retrait et recalcul",
                    )
                    reduced = database.get_document(invoice_id)
                    self.assertEqual((reduced["id"], reduced["number"]), (invoice_id, invoice_number))
                    self.assertEqual(len(reduced["lines"]), 1)
                    self.assertEqual(reduced["subtotal"], Decimal("180.00"))
                    self.assertEqual(reduced["tax_total"], Decimal("36.00"))
                    self.assertEqual(reduced["total"], Decimal("216.00"))
                    revisions_before_failure = database.list_invoice_revisions(invoice_id)
                    self.assertEqual(len(revisions_before_failure), 3)
                    for revision in revisions_before_failure:
                        self.assertTrue(
                            database.get_invoice_revision_pdf(
                                int(revision["id"]), invoice_id
                            ).startswith(b"%PDF")
                        )
                    self.assertTrue(
                        build_document_pdf(reduced, database.get_settings()).startswith(b"%PDF")
                    )

                    with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                        database.update_invoice(
                            invoice_id,
                            customer_id=customer_id,
                            issue_date=date(2092, 1, 14),
                            due_date=date(2092, 2, 14),
                            currency="MAD",
                            lines=[
                                *reduced["lines"],
                                {
                                    "item_id": 999999999,
                                    "description": "Insertion fictive invalide",
                                    "quantity": 1,
                                    "unit_price": 1,
                                },
                            ],
                            change_reason="Test fictif rollback intégral",
                        )
                    after_failure = database.get_document(invoice_id)
                    self.assertEqual(after_failure, reduced)
                    self.assertEqual(
                        len(database.list_invoice_revisions(invoice_id)),
                        len(revisions_before_failure),
                    )
            finally:
                try:
                    raw.execute("RESET ROLE")
                except psycopg.Error:
                    pass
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

    def test_supplier_purchase_payment_and_archive_persistence(self):
        supplier_id = database.add_supplier({"name": f"Fournisseur fictif {uuid.uuid4().hex[:8]}"})
        purchase_id = database.create_purchase(
            {
                "supplier_id": supplier_id,
                "purchase_date": date(2095, 1, 10),
                "invoice_reference": f"TEST-{uuid.uuid4().hex[:8]}",
                "description": "Achat fictif d'intégration",
                "subtotal": Decimal("100.00"),
                "tax_total": Decimal("20.00"),
                "total": Decimal("120.00"),
                "payment_method": "Chèque",
                "due_date": None,
            }
        )
        payment_id = database.record_supplier_payment(
            purchase_id, date(2095, 1, 11), Decimal("60.00"), "Chèque",
            cheque_status="Émis",
        )
        self.assertEqual(database.get_purchase(purchase_id)["status"], "Non payé")
        database.update_supplier_cheque_status(payment_id, "Débité")
        self.assertEqual(database.get_purchase(purchase_id)["status"], "Partiellement payé")

        with tempfile.TemporaryDirectory() as directory:
            old_data_dir = database.DATA_DIR
            database.DATA_DIR = Path(directory)
            try:
                file_id = database.save_archive_file(
                    b"%PDF-1.4 integration", "preuve.pdf", "Facture fournisseur",
                    purchase_id=purchase_id, mime_type="application/pdf",
                )
                _, content = database.read_archive_file(file_id)
                self.assertEqual(content, b"%PDF-1.4 integration")
                database.delete_archive_file(file_id)
            finally:
                database.DATA_DIR = old_data_dir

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
