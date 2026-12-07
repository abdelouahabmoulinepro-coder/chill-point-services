"""Create and restore encrypted backups of the persistent commercial archive volume."""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import subprocess
import tarfile
import tempfile
from datetime import datetime, timezone
from pathlib import Path


MAGIC = b"CPSARCHIVE1"


def _key(passphrase: str, salt: bytes):
    from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase.encode("utf-8"))


def create_bundle(storage_dir: Path) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        if storage_dir.exists():
            for path in sorted(storage_dir.rglob("*")):
                if path.is_file():
                    archive.add(path, arcname=path.relative_to(storage_dir))
    return buffer.getvalue()


def encrypt_bundle(bundle: bytes, passphrase: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    salt = os.urandom(16)
    nonce = os.urandom(12)
    encrypted = AESGCM(_key(passphrase, salt)).encrypt(nonce, bundle, MAGIC)
    return MAGIC + salt + nonce + encrypted


def decrypt_bundle(payload: bytes, passphrase: str) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if not payload.startswith(MAGIC):
        raise ValueError("Format de sauvegarde d'archives invalide.")
    offset = len(MAGIC)
    salt, nonce, encrypted = payload[offset:offset + 16], payload[offset + 16:offset + 28], payload[offset + 28:]
    return AESGCM(_key(passphrase, salt)).decrypt(nonce, encrypted, MAGIC)


def restore_bundle(bundle: bytes, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    root = destination.resolve()
    with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as archive:
        for member in archive.getmembers():
            target = (root / member.name).resolve()
            if root not in target.parents and target != root:
                raise ValueError("Chemin dangereux détecté dans la sauvegarde.")
        archive.extractall(root, filter="data")


def copy_volume_to_directory(volume_name: str, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            "docker", "run", "--rm", "-v", f"{volume_name}:/source:ro",
            "-v", f"{destination.resolve()}:/target", "alpine:3.21",
            "sh", "-c", "cp -a /source/archives/. /target/",
        ],
        capture_output=True, text=True, timeout=180, check=False,
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip())


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("--storage-dir", type=Path)
    parser.add_argument("--volume-name", default="")
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--passphrase-file", required=True, type=Path)
    args = parser.parse_args()
    passphrase = args.passphrase_file.read_text(encoding="utf-8").strip()
    if len(passphrase) < 20:
        raise RuntimeError("La phrase secrète doit contenir au moins 20 caractères.")

    if args.action == "backup":
        if not args.output_dir:
            parser.error("--output-dir est obligatoire pour backup")
        args.output_dir.mkdir(parents=True, exist_ok=True)
        if args.storage_dir:
            source = args.storage_dir
            temporary = None
        elif args.volume_name:
            temporary = tempfile.TemporaryDirectory()
            source = Path(temporary.name)
            copy_volume_to_directory(args.volume_name, source)
        else:
            parser.error("--storage-dir ou --volume-name est obligatoire")
        try:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            output = args.output_dir / f"chill-point-archives-{stamp}.tar.gz.enc"
            output.write_bytes(encrypt_bundle(create_bundle(source), passphrase))
            digest = hashlib.sha256(output.read_bytes()).hexdigest()
            output.with_suffix(output.suffix + ".sha256").write_text(
                f"{digest}  {output.name}\n", encoding="ascii"
            )
            print(output)
        finally:
            if temporary:
                temporary.cleanup()
    else:
        if not args.input or not args.storage_dir:
            parser.error("--input et --storage-dir sont obligatoires pour restore")
        restore_bundle(decrypt_bundle(args.input.read_bytes(), passphrase), args.storage_dir)


if __name__ == "__main__":
    main()
