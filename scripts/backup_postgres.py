"""Create, restore-test, encrypt, rotate, and optionally replicate a PostgreSQL dump."""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import secrets
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import psycopg

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from core.database import POSTGRES_SCHEMA_VERSION, resolve_sslmode
from scripts.config_loader import load_database_config


POSTGRES_IMAGE = "postgres:17-alpine"
MAGIC = b"CPSBACKUP1"
BACKUP_FILENAME_RE = re.compile(r"^chill-point-postgres-(\d{8}T\d{6}Z)\.dump\.enc$")


def run(command: list[str], *, environment: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    result = subprocess.run(
        command,
        cwd=ROOT_DIR,
        env=environment,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout or "erreur sans détail").strip()[-1200:]
        raise RuntimeError(
            f"Commande de sauvegarde en échec ({command[1] if len(command) > 1 else command[0]}): {detail}"
        )
    return result


def connection_parts(url: str) -> dict[str, str]:
    parsed = urlsplit(url)
    return {
        "host": parsed.hostname or "",
        "port": str(parsed.port or 5432),
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": parsed.path.lstrip("/") or "postgres",
    }


def create_dump(url: str, output: Path, *, docker_network: str = "") -> None:
    parts = connection_parts(url)
    sslmode = resolve_sslmode(url)
    output.parent.mkdir(parents=True, exist_ok=True)
    mount = f"{output.parent.resolve()}:/backup"
    command = [
        "docker", "run", "--rm",
        "-e", "PGPASSWORD",
        "-e", f"PGSSLMODE={sslmode}",
    ]
    if docker_network:
        command.extend(["--network", docker_network])
    command.extend([
        "-v", mount,
        POSTGRES_IMAGE,
        "pg_dump",
        "--host", parts["host"],
        "--port", parts["port"],
        "--username", parts["user"],
        "--dbname", parts["database"],
        "--format=custom",
        "--schema=public",
        "--no-owner",
        "--no-acl",
        "--file", f"/backup/{output.name}",
    ])
    run(command, environment={**os.environ, "PGPASSWORD": parts["password"]})
    if not output.is_file() or output.stat().st_size == 0:
        raise RuntimeError("Le dump PostgreSQL n'a pas été produit.")


def wait_for_final_postgres(container: str, password: str) -> None:
    """Wait for the final server, not the transient Docker init server."""
    initialization_complete = "PostgreSQL init process complete; ready for start up."
    for _ in range(60):
        try:
            logs = subprocess.run(
                ["docker", "logs", container],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if initialization_complete in (logs.stdout + logs.stderr):
                probe = subprocess.run(
                    [
                        "docker", "exec", "-e", f"PGPASSWORD={password}", container,
                        "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "restore_test",
                        "-Atc", "SELECT 1;",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                if probe.returncode == 0 and probe.stdout.strip() == "1":
                    return
        except subprocess.TimeoutExpired:
            pass
        time.sleep(1)
    raise RuntimeError("Le serveur PostgreSQL final du conteneur n'est pas devenu disponible.")


def source_schema_version(url: str) -> int:
    with psycopg.connect(url, sslmode=resolve_sslmode(url), connect_timeout=8) as conn:
        row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    version = int(row[0])
    if version <= 0 or version > POSTGRES_SCHEMA_VERSION:
        raise RuntimeError("Version du schéma source invalide pour la sauvegarde.")
    return version


def verify_restore(
    dump_path: Path,
    expected_schema_version: int = POSTGRES_SCHEMA_VERSION,
) -> None:
    container = f"cps-restore-{uuid.uuid4().hex[:10]}"
    password = secrets.token_urlsafe(24)
    mount = f"{dump_path.parent.resolve()}:/backup:ro"
    try:
        run([
            "docker", "run", "--detach", "--rm", "--name", container,
            "-e", f"POSTGRES_PASSWORD={password}",
            "-e", "POSTGRES_DB=restore_test",
            "-v", mount,
            POSTGRES_IMAGE,
        ])
        wait_for_final_postgres(container, password)
        run([
            "docker", "exec", "-e", f"PGPASSWORD={password}", container,
            "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "restore_test",
            "-v", "ON_ERROR_STOP=1",
            "-c", "DROP SCHEMA public CASCADE;",
        ])
        run([
            "docker", "exec", "-e", f"PGPASSWORD={password}", container,
            "pg_restore", "-h", "127.0.0.1", "-U", "postgres", "-d", "restore_test",
            "--no-owner", "--no-acl", f"/backup/{dump_path.name}",
        ])
        result = run([
            "docker", "exec", "-e", f"PGPASSWORD={password}", container,
            "psql", "-h", "127.0.0.1", "-U", "postgres", "-d", "restore_test", "-Atc",
            "SELECT COALESCE(MAX(version),0) FROM schema_migrations;",
        ])
        if result.stdout.strip() != str(expected_schema_version):
            raise RuntimeError("La restauration ne contient pas la version de schéma attendue.")
    finally:
        subprocess.run(
            ["docker", "stop", container], capture_output=True, text=True, timeout=30, check=False
        )


def encrypt_dump(dump_path: Path, passphrase: str) -> Path:
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError as error:
        raise RuntimeError("Installez requirements-backup.txt pour chiffrer les sauvegardes.") from error
    salt = os.urandom(16)
    nonce = os.urandom(12)
    key = Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase.encode("utf-8"))
    encrypted = AESGCM(key).encrypt(nonce, dump_path.read_bytes(), MAGIC)
    output = dump_path.with_suffix(dump_path.suffix + ".enc")
    output.write_bytes(MAGIC + salt + nonce + encrypted)
    dump_path.unlink()
    return output


def write_checksum(path: Path) -> Path:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    checksum = path.with_suffix(path.suffix + ".sha256")
    checksum.write_text(f"{digest}  {path.name}\n", encoding="ascii")
    return checksum


def parse_backup_timestamp(path: Path) -> datetime | None:
    match = BACKUP_FILENAME_RE.match(path.name)
    if not match:
        return None
    return datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def select_backups_to_keep(
    paths: list[Path],
    *,
    keep_daily: int = 7,
    keep_weekly: int = 4,
    keep_monthly: int = 12,
    always_keep: Path | None = None,
) -> set[Path]:
    """Select encrypted backups to retain using a GFS (daily/weekly/monthly) schedule."""
    stamped: list[tuple[datetime, Path]] = []
    for path in paths:
        timestamp = parse_backup_timestamp(path)
        if timestamp is not None:
            stamped.append((timestamp, path))
    stamped.sort(key=lambda item: item[0], reverse=True)

    kept: set[Path] = set()
    if always_keep is not None:
        kept.add(always_keep)

    daily_buckets: set[object] = set()
    weekly_buckets: set[tuple[int, int]] = set()
    monthly_buckets: set[tuple[int, int]] = set()

    for timestamp, path in stamped:
        day_key = timestamp.date()
        if day_key not in daily_buckets and len(daily_buckets) < keep_daily:
            daily_buckets.add(day_key)
            kept.add(path)
        iso_year, iso_week, _ = timestamp.isocalendar()
        week_key = (iso_year, iso_week)
        if week_key not in weekly_buckets and len(weekly_buckets) < keep_weekly:
            weekly_buckets.add(week_key)
            kept.add(path)
        month_key = (timestamp.year, timestamp.month)
        if month_key not in monthly_buckets and len(monthly_buckets) < keep_monthly:
            monthly_buckets.add(month_key)
            kept.add(path)
    return kept


def prune_backups(
    output_dir: Path,
    *,
    keep_daily: int = 7,
    keep_weekly: int = 4,
    keep_monthly: int = 12,
    always_keep: Path | None = None,
) -> list[Path]:
    candidates = [
        path for path in output_dir.iterdir()
        if path.is_file() and parse_backup_timestamp(path) is not None
    ]
    kept = select_backups_to_keep(
        candidates,
        keep_daily=keep_daily,
        keep_weekly=keep_weekly,
        keep_monthly=keep_monthly,
        always_keep=always_keep,
    )
    removed: list[Path] = []
    for path in candidates:
        if path not in kept:
            checksum = path.with_suffix(path.suffix + ".sha256")
            path.unlink(missing_ok=True)
            checksum.unlink(missing_ok=True)
            removed.append(path)
    return removed


def replicate_backup(
    encrypted_path: Path,
    checksum_path: Path,
    *,
    rclone_remote: str = "",
    rsync_target: str = "",
) -> list[str]:
    """Transfer only encrypted archive and checksum to configured external destinations."""
    if not encrypted_path.name.endswith(".enc"):
        raise RuntimeError("Seules les sauvegardes chiffrées (.enc) peuvent être transférées hors site.")
    replicated_to: list[str] = []
    if rclone_remote:
        run(["rclone", "copy", str(encrypted_path), rclone_remote])
        run(["rclone", "copy", str(checksum_path), rclone_remote])
        replicated_to.append(f"rclone:{rclone_remote}")
    if rsync_target:
        command = ["rsync", "-az"]
        ssh_key = os.environ.get("BACKUP_RSYNC_SSH_KEY", "").strip()
        if ssh_key:
            command.extend(["-e", f"ssh -i {ssh_key} -o BatchMode=yes"])
        command.extend([str(encrypted_path), str(checksum_path), rsync_target])
        run(command)
        replicated_to.append(f"rsync:{rsync_target}")
    return replicated_to


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--secrets-file", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path, default=ROOT_DIR / "backups")
    parser.add_argument("--verify-restore", action="store_true")
    parser.add_argument("--encrypt", action="store_true")
    parser.add_argument("--passphrase-file", type=Path)
    parser.add_argument("--docker-network", default=os.environ.get("BACKUP_DOCKER_NETWORK", ""))
    parser.add_argument("--prune", action="store_true")
    parser.add_argument("--keep-daily", type=int, default=7)
    parser.add_argument("--keep-weekly", type=int, default=4)
    parser.add_argument("--keep-monthly", type=int, default=12)
    parser.add_argument("--rclone-remote", default=os.environ.get("BACKUP_RCLONE_REMOTE", ""))
    parser.add_argument("--rsync-target", default=os.environ.get("BACKUP_RSYNC_TARGET", ""))
    args = parser.parse_args()
    config = load_database_config(args.secrets_file)
    expected_schema_version = source_schema_version(config.url)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dump_path = args.output_dir / f"chill-point-postgres-{timestamp}.dump"
    create_dump(config.url, dump_path, docker_network=args.docker_network.strip())
    if args.verify_restore:
        verify_restore(dump_path, expected_schema_version)
    final_path = dump_path
    if args.encrypt:
        passphrase = (
            args.passphrase_file.read_text(encoding="utf-8").strip()
            if args.passphrase_file
            else os.environ.get("BACKUP_ENCRYPTION_PASSPHRASE", "")
        )
        if len(passphrase) < 20:
            raise RuntimeError("BACKUP_ENCRYPTION_PASSPHRASE doit contenir au moins 20 caractères.")
        final_path = encrypt_dump(dump_path, passphrase)
    checksum = write_checksum(final_path)
    print(f"Sauvegarde créée: {final_path.name}")
    print(f"Empreinte créée: {checksum.name}")
    if args.verify_restore:
        print("Restauration isolée validée.")
    if args.rclone_remote or args.rsync_target:
        targets = replicate_backup(
            final_path,
            checksum,
            rclone_remote=args.rclone_remote.strip(),
            rsync_target=args.rsync_target.strip(),
        )
        print(f"Réplication externe effectuée: {', '.join(targets)}")
    if args.prune:
        removed = prune_backups(
            args.output_dir,
            keep_daily=args.keep_daily,
            keep_weekly=args.keep_weekly,
            keep_monthly=args.keep_monthly,
            always_keep=final_path if final_path.name.endswith(".enc") else None,
        )
        print(f"Rotation appliquée: {len(removed)} archive(s) expirée(s) supprimée(s).")


if __name__ == "__main__":
    main()
