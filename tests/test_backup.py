import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts.backup_postgres import encrypt_dump, wait_for_final_postgres, write_checksum
from scripts.decrypt_backup import decrypt_backup


class BackupEncryptionTest(unittest.TestCase):
    def test_encrypted_backup_round_trip_and_checksum(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.dump"
            restored = root / "restored.dump"
            payload = os.urandom(4096)
            source.write_bytes(payload)
            passphrase = "phrase-de-sauvegarde-test-assez-longue"
            encrypted = encrypt_dump(source, passphrase)
            checksum = write_checksum(encrypted)
            self.assertFalse(source.exists())
            decrypt_backup(encrypted, restored, passphrase, checksum)
            self.assertEqual(restored.read_bytes(), payload)

    def test_wrong_passphrase_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.dump"
            source.write_bytes(b"contenu fictif")
            encrypted = encrypt_dump(source, "phrase-correcte-suffisamment-longue")
            with self.assertRaises(Exception):
                decrypt_backup(
                    encrypted,
                    root / "restored.dump",
                    "phrase-incorrecte-suffisamment-longue",
                )

    @patch("scripts.backup_postgres.time.sleep")
    @patch("scripts.backup_postgres.subprocess.run")
    def test_restore_waits_for_final_server_and_uses_tcp(self, run_mock, sleep_mock):
        run_mock.side_effect = [
            CompletedProcess([], 0, stdout="initializing\n", stderr=""),
            CompletedProcess(
                [],
                0,
                stdout="PostgreSQL init process complete; ready for start up.\n",
                stderr="",
            ),
            CompletedProcess([], 0, stdout="1\n", stderr=""),
        ]

        wait_for_final_postgres("test-container", "test-password")

        self.assertEqual(run_mock.call_count, 3)
        probe_command = run_mock.call_args_list[-1].args[0]
        self.assertIn("psql", probe_command)
        self.assertIn("-h", probe_command)
        self.assertIn("127.0.0.1", probe_command)
        sleep_mock.assert_called_once_with(1)


if __name__ == "__main__":
    unittest.main()
