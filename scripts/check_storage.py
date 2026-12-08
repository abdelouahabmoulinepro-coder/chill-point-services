"""Validate private Supabase Storage configuration without exposing credentials."""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import tomllib
import uuid
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from core.storage import delete_archive_bytes, ensure_storage_ready, get_archive_bytes, put_archive_bytes


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--secrets-file", required=True, type=Path)
    args = parser.parse_args()
    payload = tomllib.loads(args.secrets_file.read_text(encoding="utf-8"))
    section = payload.get("storage") or {}
    os.environ["ARCHIVE_BACKEND"] = str(section.get("backend") or "")
    os.environ["SUPABASE_URL"] = str(section.get("url") or "")
    os.environ["SUPABASE_STORAGE_KEY"] = str(
        section.get("secret_key") or section.get("service_role_key") or ""
    )
    os.environ["SUPABASE_STORAGE_BUCKET"] = str(section.get("bucket") or "")

    config = ensure_storage_ready()
    if config["backend"] != "supabase":
        raise RuntimeError("La production Streamlit doit utiliser le backend Supabase Storage.")

    object_name = f"preflight-{uuid.uuid4().hex}.pdf"
    probe = b"%PDF-1.4\n% Chill Point Storage preflight\n"
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        put_archive_bytes(root, object_name, probe, "application/pdf")
        try:
            if get_archive_bytes(root, object_name) != probe:
                raise RuntimeError("Le contrôle de lecture Supabase Storage a échoué.")
        finally:
            delete_archive_bytes(root, object_name)
    print("Supabase Storage prêt: bucket privé, écriture, lecture et suppression validées.")


if __name__ == "__main__":
    main()
