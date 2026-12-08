from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError


MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
ALLOWED_MIME_TYPES = ("application/pdf", "image/jpeg", "image/png")


class ArchiveStorageError(RuntimeError):
    pass


def _secret_storage_section() -> Mapping[str, Any]:
    try:
        section = st.secrets.get("storage", {})
    except (StreamlitSecretNotFoundError, FileNotFoundError):
        return {}
    return section if isinstance(section, Mapping) else {}


def storage_config() -> dict[str, str]:
    section = _secret_storage_section()
    backend = os.environ.get("ARCHIVE_BACKEND", str(section.get("backend", "local"))).strip().lower()
    if backend not in {"local", "supabase"}:
        raise ArchiveStorageError("ARCHIVE_BACKEND doit valoir 'local' ou 'supabase'.")
    if backend == "local":
        return {"backend": backend}

    url = os.environ.get("SUPABASE_URL", str(section.get("url", ""))).strip().rstrip("/")
    key = os.environ.get(
        "SUPABASE_STORAGE_KEY",
        str(section.get("secret_key") or section.get("service_role_key") or ""),
    ).strip()
    bucket = os.environ.get(
        "SUPABASE_STORAGE_BUCKET", str(section.get("bucket", "chill-point-archives"))
    ).strip()
    if not url or not key or not bucket:
        raise ArchiveStorageError(
            "Le stockage Supabase nécessite url, secret_key et bucket dans [storage]."
        )
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".supabase.co"):
        raise ArchiveStorageError("L'URL Supabase Storage doit utiliser HTTPS sur un domaine supabase.co.")
    if any(character not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for character in bucket.lower()):
        raise ArchiveStorageError("Nom de bucket Supabase Storage invalide.")
    return {"backend": backend, "url": url, "key": key, "bucket": bucket}


def _request(
    config: Mapping[str, str],
    method: str,
    path: str,
    *,
    content: bytes | None = None,
    content_type: str = "application/json",
    extra_headers: Mapping[str, str] | None = None,
) -> bytes:
    headers = {
        "Authorization": f"Bearer {config['key']}",
        "apikey": config["key"],
        "Content-Type": content_type,
    }
    if extra_headers:
        headers.update(extra_headers)
    request = Request(
        f"{config['url']}/storage/v1/{path.lstrip('/')}",
        data=content,
        headers=headers,
        method=method,
    )
    try:
        with urlopen(request, timeout=20) as response:
            return response.read()
    except HTTPError as error:
        raise ArchiveStorageError(
            f"Supabase Storage a refusé l'opération ({error.code})."
        ) from error
    except (URLError, TimeoutError) as error:
        raise ArchiveStorageError("Supabase Storage est momentanément indisponible.") from error


@lru_cache(maxsize=4)
def _ensure_private_bucket(url: str, key: str, bucket: str) -> None:
    config = {"url": url, "key": key, "bucket": bucket}
    try:
        details = json.loads(
            _request(config, "GET", f"bucket/{quote(bucket, safe='')}").decode("utf-8")
        )
        if bool(details.get("public")):
            raise ArchiveStorageError("Le bucket d'archives Supabase doit rester privé.")
        return
    except ArchiveStorageError as error:
        cause = error.__cause__
        if not isinstance(cause, HTTPError) or cause.code != 404:
            raise

    payload = json.dumps(
        {
            "id": bucket,
            "name": bucket,
            "public": False,
            "file_size_limit": MAX_ARCHIVE_BYTES,
            "allowed_mime_types": list(ALLOWED_MIME_TYPES),
        }
    ).encode("utf-8")
    _request(config, "POST", "bucket", content=payload)


def ensure_storage_ready() -> dict[str, str]:
    config = storage_config()
    if config["backend"] == "supabase":
        _ensure_private_bucket(config["url"], config["key"], config["bucket"])
    return config


def put_archive_bytes(local_root: Path, stored_name: str, content: bytes, mime_type: str) -> None:
    config = ensure_storage_ready()
    if config["backend"] == "local":
        local_root.mkdir(parents=True, exist_ok=True)
        target = local_root / stored_name
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_bytes(content)
        temporary.replace(target)
        return
    object_path = f"object/{quote(config['bucket'], safe='')}/{quote(stored_name, safe='')}"
    _request(
        config,
        "POST",
        object_path,
        content=content,
        content_type=mime_type,
        extra_headers={"x-upsert": "false", "cache-control": "private, max-age=0"},
    )


def get_archive_bytes(local_root: Path, stored_name: str) -> bytes:
    config = ensure_storage_ready()
    if config["backend"] == "local":
        root = local_root.resolve()
        path = (root / stored_name).resolve()
        if path.parent != root or not path.is_file():
            raise ArchiveStorageError("Le fichier archivé est indisponible.")
        return path.read_bytes()
    object_path = f"object/{quote(config['bucket'], safe='')}/{quote(stored_name, safe='')}"
    return _request(config, "GET", object_path)


def delete_archive_bytes(local_root: Path, stored_name: str) -> None:
    config = ensure_storage_ready()
    if config["backend"] == "local":
        (local_root / stored_name).unlink(missing_ok=True)
        return
    object_path = f"object/{quote(config['bucket'], safe='')}/{quote(stored_name, safe='')}"
    _request(config, "DELETE", object_path)
