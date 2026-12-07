import os
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from core import database
from core.pdf_export import build_document_pdf
from scripts.backup_archives import create_bundle, decrypt_bundle, encrypt_bundle, restore_bundle


class FunctionalEvolutionTest(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.old_data_dir, self.old_db_path = database.DATA_DIR, database.DB_PATH
        database.DATA_DIR = Path(self.temp_dir.name)
        database.DB_PATH = database.DATA_DIR / "test.db"
        self.backend_patch = patch("core.database.get_backend_name", return_value="sqlite")
        self.backend_patch.start()
        database.init_db()

    def tearDown(self):
        self.backend_patch.stop()
        database.DATA_DIR, database.DB_PATH = self.old_data_dir, self.old_db_path
        self.temp_dir.cleanup()

    def test_document_line_types_ttc_rounding_and_revision_for_every_type(self):
        customer_id = database.add_customer({"name": "Client évolution"})
        lines = [
            {
                "line_type": "CLASSIC", "description": "Installation", "quantity": 2,
                "unit": "heure", "unit_price": 120, "vat_rate": 20,
            },
            {
                "line_type": "FLAT",
                "description": "Configuration réseau\n- Routeur\n- Imprimantes\n- Tests",
                "unit_price": 120, "vat_rate": 20,
            },
            {"line_type": "DESCRIPTION", "description": "Intervention sur rendez-vous."},
        ]
        for doc_type, status in (
            ("DEVIS", "Brouillon"), ("PROFORMA", "Brouillon"),
            ("FACTURE", "Brouillon"), ("BL", "Brouillon"),
        ):
            document_id, number = database.create_document(
                doc_type=doc_type, customer_id=customer_id, issue_date=date(2026, 12, 1),
                due_date=None, status=status, currency="MAD", lines=lines,
                price_input_mode="TTC",
            )
            document = database.get_document(document_id)
            self.assertEqual(document["price_input_mode"], "TTC")
            self.assertEqual(float(document["subtotal"]), 300.0)
            self.assertEqual(float(document["tax_total"]), 60.0)
            self.assertEqual(float(document["total"]), 360.0)
            self.assertEqual(document["lines"][2]["line_type"], "DESCRIPTION")
            self.assertTrue(build_document_pdf(document, database.get_settings()).startswith(b"%PDF"))

            database.update_document(
                document_id, customer_id=customer_id, issue_date=date(2026, 12, 2),
                due_date=None, currency="MAD", lines=lines,
                change_reason=f"Correction {number}", price_input_mode="TTC",
            )
            self.assertEqual(len(database.list_document_revisions(document_id)), 1)
            self.assertTrue(
                database.get_document_revision_pdf(
                    database.list_document_revisions(document_id)[0]["id"], document_id
                ).startswith(b"%PDF")
            )

    def test_suppliers_purchases_cheques_due_dates_and_archives(self):
        supplier_id = database.add_supplier(
            {"name": "Fournisseur Test", "email": "fournisseur@example.test", "ice": "ICE123"}
        )
        purchase_id = database.create_purchase(
            {
                "supplier_id": supplier_id, "purchase_date": date(2026, 12, 1),
                "invoice_reference": "FA-TEST", "description": "Matériel",
                "subtotal": 100, "tax_total": 20, "total": 120,
                "payment_method": "Chèque", "due_date": None,
            }
        )
        payment_id = database.record_supplier_payment(
            purchase_id, date(2026, 12, 2), 60, "Chèque", cheque_status="Émis"
        )
        purchase = database.get_purchase(purchase_id)
        self.assertEqual(float(purchase["paid_amount"]), 0.0)
        self.assertEqual(purchase["status"], "Non payé")
        database.update_supplier_cheque_status(payment_id, "Débité")
        purchase = database.get_purchase(purchase_id)
        self.assertEqual(float(purchase["paid_amount"]), 60.0)
        self.assertEqual(purchase["status"], "Partiellement payé")

        file_id = database.save_archive_file(
            b"%PDF-1.4 test", "facture.pdf", "Facture fournisseur", purchase_id=purchase_id,
            mime_type="application/pdf",
        )
        metadata, content = database.read_archive_file(file_id)
        self.assertEqual(metadata["original_name"], "facture.pdf")
        self.assertEqual(content, b"%PDF-1.4 test")
        payment_file_id = database.save_archive_file(
            b"image-test", "cheque.jpg", "Chèque scanné",
            supplier_payment_id=payment_id, mime_type="image/jpeg",
        )
        self.assertEqual(len(database.list_archive_files(supplier_id=supplier_id)), 2)
        self.assertEqual(len(database.get_purchase(purchase_id)["files"]), 2)

        passphrase = "phrase-secrete-de-test-tres-longue"
        encrypted = encrypt_bundle(create_bundle(database.archive_storage_dir()), passphrase)
        with tempfile.TemporaryDirectory() as restore_dir:
            restore_bundle(decrypt_bundle(encrypted, passphrase), Path(restore_dir))
            self.assertTrue(any(Path(restore_dir).iterdir()))

        database.delete_archive_file(file_id)
        database.delete_archive_file(payment_file_id)
        self.assertEqual(database.list_archive_files(), [])
        with self.assertRaises(database.SupplierInUseError):
            database.delete_supplier(supplier_id)


if __name__ == "__main__":
    unittest.main()
