import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from unittest.mock import patch
from pathlib import Path

from core import database
from core.formatting import amount_in_words
from core.pdf_export import build_document_pdf


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.secrets_patch = patch("core.database._secret_database_section", return_value={})
        self.secrets_patch.start()
        self.backend_patch = patch.dict("os.environ", {"DB_BACKEND": "sqlite"})
        self.backend_patch.start()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir, self.old_db_path = database.DATA_DIR, database.DB_PATH
        database.DATA_DIR = Path(self.temp_dir.name)
        database.DB_PATH = database.DATA_DIR / "test.db"
        database.init_db()

    def tearDown(self):
        database.DATA_DIR, database.DB_PATH = self.old_data_dir, self.old_db_path
        self.temp_dir.cleanup()
        self.backend_patch.stop()
        self.secrets_patch.stop()

    def test_complete_sales_workflow(self):
        customer_id = database.add_customer({"name": "Client Test"})
        item_id = database.add_item({"name": "Conseil", "kind": "Service", "unit": "heure", "unit_price": 100, "vat_rate": 20})
        document_id, number = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2026, 8, 28),
            due_date=date(2026, 9, 28),
            status="Envoyée",
            currency="EUR",
            lines=[{"item_id": item_id, "description": "Conseil", "quantity": 2, "unit": "heure", "unit_price": 100, "discount_rate": 0, "vat_rate": 20}],
        )
        self.assertEqual(number, "FA-2026/000001")
        document = database.get_document(document_id)
        self.assertEqual(document["total"], 240.0)
        database.record_payment(document_id, date(2026, 8, 28), 100, "Virement bancaire")
        document = database.get_document(document_id)
        self.assertEqual(document["paid_amount"], 100.0)
        self.assertEqual(document["status"], "Partiellement payée")
        pdf = build_document_pdf(document, database.get_settings())
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertGreater(len(pdf), 1000)

    def test_company_settings_boolean_is_normalized_for_both_backends(self):
        database.update_settings({"show_prices_on_delivery_note": 0})
        self.assertFalse(bool(database.get_settings()["show_prices_on_delivery_note"]))

        database.update_settings({"show_prices_on_delivery_note": True})
        self.assertTrue(bool(database.get_settings()["show_prices_on_delivery_note"]))

    def test_customer_update_delete_and_dependency_protection(self):
        control_id = database.add_customer({"name": "Client témoin"})
        customer_id = database.add_customer(
            {
                "name": "Client fictif initial",
                "code": "TEST-MODIFY",
                "email": "initial@example.test",
            }
        )

        database.update_customer(
            customer_id,
            {
                "name": "Client fictif modifié",
                "kind": "Particulier",
                "contact_name": "Contact test",
                "email": "modified@example.test",
                "phone": "0000000000",
                "address": "Adresse fictive",
                "tax_id": "ICE-TEST",
                "code": "TEST-MODIFIED",
            },
        )
        updated = database.get_customer(customer_id)
        self.assertEqual(updated["id"], customer_id)
        self.assertEqual(updated["name"], "Client fictif modifié")
        self.assertEqual(updated["email"], "modified@example.test")

        database.delete_customer(customer_id)
        self.assertIsNone(database.get_customer(customer_id))

        protected_id = database.add_customer({"name": "Client avec facture"})
        document_id, _ = database.create_document(
            doc_type="FACTURE",
            customer_id=protected_id,
            issue_date=date(2026, 9, 1),
            due_date=None,
            status="Envoyée",
            currency="MAD",
            lines=[{"description": "Test dépendance", "quantity": 1, "unit_price": 100}],
        )
        database.record_payment(document_id, date(2026, 9, 2), 10, "Test")

        with self.assertRaises(database.CustomerInUseError):
            database.delete_customer(protected_id)

        self.assertIsNotNone(database.get_customer(protected_id))
        self.assertEqual(database.get_document(document_id)["customer_id"], protected_id)
        self.assertEqual(database.get_customer(control_id)["name"], "Client témoin")

    def test_invoice_update_archive_and_protections(self):
        first_customer = database.add_customer({"name": "Client facture initial"})
        second_customer = database.add_customer({"name": "Client facture modifié"})
        invoice_id, invoice_number = database.create_document(
            doc_type="FACTURE",
            customer_id=first_customer,
            issue_date=date(2026, 10, 1),
            due_date=date(2026, 10, 31),
            status="Brouillon",
            currency="MAD",
            lines=[{"description": "Ligne initiale", "quantity": 1, "unit_price": 100}],
            notes="Note initiale",
            terms="Conditions initiales",
        )

        database.update_invoice(
            invoice_id,
            customer_id=second_customer,
            issue_date=date(2026, 10, 2),
            due_date=date(2026, 11, 2),
            currency="EUR",
            lines=[
                {
                    "description": "Prestation modifiée",
                    "quantity": 2,
                    "unit": "heure",
                    "unit_price": 100,
                    "discount_rate": 10,
                    "vat_rate": 20,
                },
                {
                    "description": "Produit ajouté",
                    "quantity": 1,
                    "unit": "unité",
                    "unit_price": 50,
                    "discount_rate": 0,
                    "vat_rate": 0,
                },
            ],
            notes="Note modifiée",
            terms="Conditions modifiées",
            change_reason="Correction commerciale",
        )
        updated = database.get_document(invoice_id)
        self.assertEqual(updated["id"], invoice_id)
        self.assertEqual(updated["number"], invoice_number)
        self.assertEqual(updated["customer_id"], second_customer)
        self.assertEqual(updated["issue_date"], "2026-10-02")
        self.assertEqual(updated["subtotal"], 230.0)
        self.assertEqual(updated["tax_total"], 36.0)
        self.assertEqual(updated["total"], 266.0)
        self.assertEqual(len(updated["lines"]), 2)
        self.assertTrue(build_document_pdf(updated, database.get_settings()).startswith(b"%PDF"))

        database.archive_invoice(invoice_id)
        archived = database.get_document(invoice_id)
        self.assertEqual(archived["status"], "Annulée")
        self.assertEqual(archived["number"], invoice_number)
        self.assertEqual(len(archived["lines"]), 2)
        self.assertNotIn(
            invoice_id,
            [row["id"] for row in database.list_documents(include_archived=False)],
        )

        next_id, next_number = database.create_document(
            doc_type="FACTURE",
            customer_id=first_customer,
            issue_date=date(2026, 10, 3),
            due_date=None,
            status="Brouillon",
            currency="MAD",
            lines=[{"description": "Facture suivante", "quantity": 1, "unit_price": 10}],
        )
        self.assertNotEqual(next_id, invoice_id)
        self.assertNotEqual(next_number, invoice_number)

        paid_id, _ = database.create_document(
            doc_type="FACTURE",
            customer_id=first_customer,
            issue_date=date(2026, 10, 4),
            due_date=None,
            status="Brouillon",
            currency="MAD",
            lines=[{"description": "Facture payée", "quantity": 1, "unit_price": 100}],
        )
        database.record_payment(paid_id, date(2026, 10, 4), 10, "Test")
        with self.assertRaises(database.InvoiceModificationError):
            database.update_invoice(
                paid_id,
                customer_id=second_customer,
                issue_date=date(2026, 10, 5),
                due_date=None,
                currency="MAD",
                lines=[{"description": "Modification refusée", "quantity": 1, "unit_price": 1}],
                change_reason="Test de protection des paiements",
            )
        with self.assertRaises(database.InvoiceArchiveError):
            database.archive_invoice(paid_id)
        self.assertEqual(len(database.get_document(paid_id)["payments"]), 1)

        database.update_document_status(next_id, "Envoyée")
        with self.assertRaises(ValueError):
            database.update_document_status(next_id, "Brouillon")
        database.update_document(
            next_id,
            customer_id=second_customer,
            issue_date=date(2026, 10, 5),
            due_date=None,
            currency="MAD",
            lines=[{"description": "Modification autorisée", "quantity": 1, "unit_price": 1}],
            change_reason="Correction après envoi",
        )
        self.assertEqual(database.get_document(next_id)["status"], "Envoyée")
        delivery_note_id, _ = database.convert_document(next_id, "BL")
        with self.assertRaises(database.InvoiceArchiveError):
            database.archive_invoice(next_id)
        self.assertEqual(database.get_document(delivery_note_id)["source_document_id"], next_id)

    def test_document_conversion_reuses_existing_conversion(self):
        customer_id = database.add_customer({"name": "Client Test"})
        quote_id, _ = database.create_document(
            doc_type="DEVIS",
            customer_id=customer_id,
            issue_date=date(2026, 8, 28),
            due_date=date(2026, 9, 12),
            status="Accepté",
            currency="EUR",
            lines=[{"description": "Forfait", "quantity": 1, "unit": "forfait", "unit_price": 500, "discount_rate": 0, "vat_rate": 20}],
        )
        first_id, first_number = database.convert_document(quote_id, "FACTURE")
        second_id, second_number = database.convert_document(quote_id, "FACTURE")
        self.assertEqual((first_id, first_number), (second_id, second_number))

    def test_reference_profile_preserves_historical_numbering(self):
        imported = database.apply_reference_data()
        self.assertEqual(imported, {"customers": 3, "items": 4})
        customer_id = database.list_customers()[0]["id"]
        _, number = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2026, 8, 28),
            due_date=date(2026, 9, 28),
            status="Brouillon",
            currency="MAD",
            lines=[{"description": "Test", "quantity": 1, "unit": "unité", "unit_price": 100, "discount_rate": 0, "vat_rate": 20}],
        )
        self.assertEqual(number, "FA-2026/000006")
        self.assertEqual(
            amount_in_words(16900.80, "MAD"),
            "SEIZE MILLE NEUF CENTS DIRHAMS ET QUATRE-VINGTS CENTIMES",
        )

    def test_public_client_request_workflow(self):
        request_id = database.add_client_request(
            {
                "full_name": "Client Public",
                "company_name": "Entreprise Exemple",
                "email": "client@example.com",
                "phone": "",
                "request_type": "Prestation de services",
                "subject": "Besoin d'accompagnement",
                "message": "Nous souhaitons recevoir une proposition détaillée pour notre projet.",
                "preferred_contact": "E-mail",
            }
        )
        request = database.get_client_request(request_id)
        self.assertEqual(request["status"], "Nouvelle")
        self.assertEqual(database.list_client_requests()[0]["full_name"], "Client Public")

        database.update_client_request_status(request_id, "En cours")
        self.assertEqual(database.get_client_request(request_id)["status"], "En cours")

        with self.assertRaises(ValueError):
            database.add_client_request(
                {
                    "full_name": "Client Public",
                    "email": "client@example.com",
                    "request_type": "Autre besoin",
                    "message": "Deuxième demande envoyée beaucoup trop rapidement pour être acceptée.",
                }
            )

    def test_financial_rounding_is_decimal_and_lines_reconcile(self):
        lines, subtotal, tax_total, total = database.calculate_lines(
            [
                {
                    "description": f"Ligne {index}",
                    "quantity": 1,
                    "unit_price": Decimal("0.005"),
                    "discount_rate": 0,
                    "vat_rate": 0,
                }
                for index in range(3)
            ]
        )
        self.assertEqual(subtotal, Decimal("0.03"))
        self.assertEqual(tax_total, Decimal("0.00"))
        self.assertEqual(total, Decimal("0.03"))
        self.assertEqual(sum(line["line_total"] for line in lines), total)

    def test_failed_document_rolls_back_number(self):
        with self.assertRaises(database.DatabaseIntegrityError):
            database.create_document(
                doc_type="FACTURE",
                customer_id=999999,
                issue_date=date(2026, 8, 28),
                due_date=None,
                status="Brouillon",
                currency="MAD",
                lines=[{"description": "Test", "quantity": 1, "unit_price": 100}],
            )
        customer_id = database.add_customer({"name": "Client valide"})
        _, number = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2026, 8, 28),
            due_date=None,
            status="Brouillon",
            currency="MAD",
            lines=[{"description": "Test", "quantity": 1, "unit_price": 100}],
        )
        self.assertEqual(number, "FA-2026/000001")

    def test_concurrent_document_numbers_are_unique(self):
        customer_id = database.add_customer({"name": "Client concurrence"})

        def create_one(_: int) -> str:
            return database.create_document(
                doc_type="FACTURE",
                customer_id=customer_id,
                issue_date=date(2026, 8, 28),
                due_date=None,
                status="Brouillon",
                currency="MAD",
                lines=[{"description": "Test", "quantity": 1, "unit_price": 10}],
            )[1]

        with ThreadPoolExecutor(max_workers=6) as executor:
            numbers = list(executor.map(create_one, range(12)))
        self.assertEqual(len(numbers), len(set(numbers)))
        self.assertEqual(sorted(numbers), [f"FA-2026/{index:06d}" for index in range(1, 13)])

    def test_payment_cannot_exceed_remaining_balance(self):
        customer_id = database.add_customer({"name": "Client paiement"})
        document_id, _ = database.create_document(
            doc_type="FACTURE",
            customer_id=customer_id,
            issue_date=date(2026, 8, 28),
            due_date=None,
            status="Envoyée",
            currency="MAD",
            lines=[{"description": "Test", "quantity": 1, "unit_price": 100}],
        )
        database.record_payment(document_id, date(2026, 8, 28), Decimal("60.00"), "Virement")
        with self.assertRaises(ValueError):
            database.record_payment(document_id, date(2026, 8, 28), Decimal("60.01"), "Virement")


class BackendSelectionTest(unittest.TestCase):
    def setUp(self):
        self.secrets_patch = patch("core.database._secret_database_section", return_value={})
        self.secrets_patch.start()

    def tearDown(self):
        self.secrets_patch.stop()
    def test_postgres_uri_rejects_unescaped_reserved_characters(self):
        malformed = "postgresql://role:password@part@pooler.example.test:5432/postgres"
        with patch.dict(
            "os.environ",
            {"DB_BACKEND": "postgres", "DATABASE_URL": malformed},
            clear=False,
        ):
            with self.assertRaises(database.DatabaseConfigurationError):
                database.init_db()

    def test_postgres_uri_rejects_wrong_project_ref(self):
        url = "postgresql://role.expectedref:password@pooler.supabase.com:5432/postgres"
        with patch.dict(
            "os.environ",
            {
                "DB_BACKEND": "postgres",
                "DATABASE_URL": url,
                "DB_PROJECT_REF": "differentref",
            },
            clear=False,
        ):
            with self.assertRaises(database.DatabaseConfigurationError):
                database.init_db()

    def test_postgres_configuration_never_falls_back_to_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            old_data_dir, old_db_path = database.DATA_DIR, database.DB_PATH
            database.DATA_DIR = Path(directory)
            database.DB_PATH = database.DATA_DIR / "must-not-exist.db"
            try:
                with patch.dict(
                    "os.environ",
                    {"DB_BACKEND": "postgres", "DATABASE_URL": ""},
                    clear=False,
                ):
                    with self.assertRaises(database.DatabaseConfigurationError):
                        database.init_db()
                self.assertFalse(database.DB_PATH.exists())
            finally:
                database.DATA_DIR, database.DB_PATH = old_data_dir, old_db_path

    def test_sslmode_is_strict_for_remote_hosts_and_configurable_for_local_docker(self):
        self.assertEqual(
            database.resolve_sslmode("postgresql://user:pass@pooler.supabase.com:5432/postgres"),
            "require",
        )
        self.assertEqual(
            database.resolve_sslmode(
                "postgresql://user:pass@pooler.supabase.com:5432/postgres?sslmode=verify-full"
            ),
            "verify-full",
        )
        with self.assertRaises(database.DatabaseConfigurationError):
            database.resolve_sslmode(
                "postgresql://user:pass@db.example.com:5432/postgres?sslmode=disable"
            )
        for local_host in ("postgres", "localhost", "127.0.0.1", "172.18.0.2", "[::1]"):
            self.assertEqual(
                database.resolve_sslmode(
                    f"postgresql://user:pass@{local_host}:5432/chill_point?sslmode=disable"
                ),
                "disable",
            )
            self.assertEqual(
                database.resolve_sslmode(f"postgresql://user:pass@{local_host}:5432/chill_point"),
                "require",
            )


if __name__ == "__main__":
    unittest.main()
