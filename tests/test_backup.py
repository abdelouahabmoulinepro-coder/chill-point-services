import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from scripts.backup_postgres import (
    encrypt_dump,
    prune_backups,
    replicate_backup,
    wait_for_final_postgres,
    write_checksum,
)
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

    def test_gfs_rotation_keeps_daily_weekly_monthly_and_removes_paired_checksums(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            base = datetime(2026, 12, 3, 1, 30, 0, tzinfo=timezone.utc)
            created = []
            # 45 daily backups spanning > 1 month and > 6 weeks
            for offset in range(45):
                ts = (base - timedelta(days=offset)).strftime("%Y%m%dT%H%M%SZ")
                enc = root / f"chill-point-postgres-{ts}.dump.enc"
                sha = root / f"chill-point-postgres-{ts}.dump.enc.sha256"
                enc.write_bytes(b"enc")
                sha.write_text("0" * 64 + f"  {enc.name}\n", encoding="ascii")
                created.append(enc)
            unrelated = root / "notes.txt"
            unrelated.write_text("keep", encoding="utf-8")

            removed = prune_backups(
                root,
                keep_daily=7,
                keep_weekly=4,
                keep_monthly=12,
                always_keep=created[0],
            )
            remaining = sorted(p.name for p in root.glob("chill-point-postgres-*.dump.enc"))
            self.assertTrue(unrelated.exists())
            self.assertIn(created[0].name, remaining)
            self.assertGreater(len(removed), 30)
            self.assertLessEqual(len(remaining), 7 + 4 + 12)
            for item in removed:
                self.assertFalse(item.exists())
                self.assertFalse(item.with_suffix(item.suffix + ".sha256").exists())

    @patch("scripts.backup_postgres.run")
    def test_replicate_backup_transfers_only_encrypted_artifacts(self, run_mock):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plain = root / "plain.dump"
            plain.write_bytes(b"plain")
            checksum = write_checksum(plain)
            with self.assertRaises(RuntimeError):
                replicate_backup(plain, checksum, rclone_remote="offsite:bucket")

            enc = root / "chill-point-postgres-20261203T013000Z.dump.enc"
            enc.write_bytes(b"enc")
            enc_sha = write_checksum(enc)
            targets = replicate_backup(
                enc,
                enc_sha,
                rclone_remote="offsite:cps-backups",
                rsync_target="backup@offsite.example:/backups/cps/",
            )
            self.assertEqual(
                targets,
                ["rclone:offsite:cps-backups", "rsync:backup@offsite.example:/backups/cps/"],
            )
            self.assertEqual(run_mock.call_count, 3)


if __name__ == "__main__":
    unittest.main()
