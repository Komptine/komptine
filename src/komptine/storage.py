"""Document-file storage: a local folder, or a Cloudflare R2 (S3-compatible) bucket.

Every file is stored under its key — the MD5 content hash, ``document_files.id``.
``KOMPTINE_FILES_DIR`` (local mode, ``komptine setup``) names a folder on this computer;
otherwise the ``R2_*`` variables name a bucket.  The functions below behave the
same on both; a company has one store, so setting both is refused.
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import quote, unquote

from komptine.exceptions import StorageError

_client = None
#: ``(client, R2 settings)`` of the client :func:`_get_client` built, so that another
#: company's settings in the same process get another client.
_built: tuple[object, tuple[str, ...]] | None = None

NOT_CONFIGURED = (
    "File storage is not configured: set KOMPTINE_FILES_DIR (a folder on this computer, "
    "created by `komptine setup`) or R2_ENDPOINT_URL, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY "
    "and R2_BUCKET_NAME."
)

# A key names one file inside the folder: no separators, no leading dot.
_KEY_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z._-]{0,127}")

# The local folder keeps each file's original name and type beside it, as R2 does
# in the object's metadata.
_META_DIR = ".meta"


def is_r2_configured() -> bool:
    return all(
        os.environ.get(k)
        for k in ("R2_ENDPOINT_URL", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME")
    )


def files_dir() -> Path | None:
    """The local documents folder (``KOMPTINE_FILES_DIR``); None when files live in R2."""
    raw = (os.environ.get("KOMPTINE_FILES_DIR") or "").strip()
    return Path(raw).expanduser() if raw else None


def _local_dir() -> Path | None:
    """The local folder when it is the store, refusing a company configured for both."""
    folder = files_dir()
    if folder is not None and is_r2_configured():
        raise StorageError(
            "Both KOMPTINE_FILES_DIR and the R2_* variables are set: a company has one file "
            "store — keep only one of them."
        )
    return folder


def backend() -> str | None:
    """Where document files live: ``"local"`` (a folder), ``"r2"`` (a bucket) or None."""
    if _local_dir() is not None:
        return "local"
    return "r2" if is_r2_configured() else None


def is_configured() -> bool:
    """Whether document files can be stored and read: a local folder or an R2 bucket."""
    return backend() is not None


def _r2_settings(prefix: str) -> tuple[str, ...]:
    names = ("ENDPOINT_URL", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY", "REGION")
    return tuple(os.environ.get(f"{prefix}_{name}", "") for name in names)


def _get_client():
    """The R2 client of the current settings.

    One process can serve two companies in turn (``db._invalidate_cache()`` then the other
    company's environment): the client built for the first must not serve the second.
    """
    global _client, _built
    settings = _r2_settings("R2")
    if _client is not None and (
        _built is None or _built[0] is not _client or _built[1] == settings
    ):
        return _client  # set from outside, or built for these settings

    _client = _new_r2_client("R2")
    _built = (_client, settings)
    return _client


def _new_r2_client(prefix: str):
    """Create a client using the named, isolated R2 environment namespace."""
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=os.environ[f"{prefix}_ENDPOINT_URL"],
        aws_access_key_id=os.environ[f"{prefix}_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ[f"{prefix}_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4"),
        region_name=os.environ.get(f"{prefix}_REGION", "auto"),
    )


def _bucket() -> str:
    return os.environ["R2_BUCKET_NAME"]


def _require_configured() -> None:
    if not is_configured():
        raise StorageError(NOT_CONFIGURED)


def _local_paths(folder: Path, key: str) -> tuple[Path, Path]:
    """The file and its metadata for ``key``, refusing a key that leaves the folder."""
    if not _KEY_RE.fullmatch(key):
        raise StorageError(f"Invalid storage key: {key!r}")
    return folder / key, folder / _META_DIR / f"{key}.json"


def _write_atomically(path: Path, data: bytes) -> None:
    """Write through a temporary file, so a reader never sees half a file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def upload_file(
    doc_id: str,
    data: bytes,
    filename: str,
    content_type: str | None = None,
) -> str:
    _require_configured()

    if not content_type:
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"

    folder = _local_dir()
    if folder is not None:
        path, meta = _local_paths(folder, doc_id)
        try:
            _write_atomically(path, data)
            metadata = {"filename": filename, "content_type": content_type}
            _write_atomically(meta, json.dumps(metadata, ensure_ascii=False).encode("utf-8"))
        except OSError as exc:
            msg = f"Failed to store file for document {doc_id}: {exc}"
            raise StorageError(msg) from exc
        return doc_id

    try:
        _get_client().put_object(
            Bucket=_bucket(),
            Key=doc_id,
            Body=data,
            ContentType=content_type,
            Metadata={"original_filename": quote(filename, safe="")},
        )
    except Exception as exc:
        msg = f"Failed to upload file for document {doc_id}: {exc}"
        raise StorageError(msg) from exc
    return doc_id


def download_file(doc_id: str) -> tuple[bytes, str, str]:
    _require_configured()

    folder = _local_dir()
    if folder is not None:
        path, meta = _local_paths(folder, doc_id)
        if not path.is_file():
            raise StorageError(f"File not found in storage: {doc_id}")
        try:
            data = path.read_bytes()
            metadata = json.loads(meta.read_text(encoding="utf-8")) if meta.is_file() else {}
        except (OSError, ValueError) as exc:
            msg = f"Failed to read file for document {doc_id}: {exc}"
            raise StorageError(msg) from exc
        filename = metadata.get("filename", doc_id)
        content_type = metadata.get("content_type", "application/octet-stream")
        return data, filename, content_type

    try:
        resp = _get_client().get_object(Bucket=_bucket(), Key=doc_id)
        data = resp["Body"].read()
        content_type = resp.get("ContentType", "application/octet-stream")
        metadata = resp.get("Metadata", {})
        filename = unquote(metadata.get("original_filename", doc_id))
        return data, filename, content_type
    except _get_client().exceptions.NoSuchKey as exc:
        msg = f"File not found in storage: {doc_id}"
        raise StorageError(msg) from exc
    except Exception as exc:
        msg = f"Failed to download file for document {doc_id}: {exc}"
        raise StorageError(msg) from exc


def delete_file(doc_id: str) -> None:
    _require_configured()

    folder = _local_dir()
    if folder is not None:
        path, meta = _local_paths(folder, doc_id)
        try:
            path.unlink(missing_ok=True)
            meta.unlink(missing_ok=True)
        except OSError as exc:
            msg = f"Failed to delete file for document {doc_id}: {exc}"
            raise StorageError(msg) from exc
        return

    try:
        _get_client().delete_object(Bucket=_bucket(), Key=doc_id)
    except Exception as exc:
        msg = f"Failed to delete file for document {doc_id}: {exc}"
        raise StorageError(msg) from exc


def list_keys(bucket: str | None = None) -> set[str]:
    """Return the set of all object keys in a komptine bucket (or the local folder).

    Keys are MD5 content hashes (= ``document_files.id``), so this is the
    authoritative set of file hashes already stored for the company.
    ``bucket`` defaults to the configured ``R2_BUCKET_NAME``; pass an explicit
    name to scan another company's bucket with the same shared credentials
    (R2 only: a local folder has no buckets).
    """
    _require_configured()

    folder = _local_dir()
    if folder is not None:
        if bucket is not None:
            raise StorageError("A local documents folder has no buckets to choose from")
        if not folder.is_dir():
            return set()
        return {p.name for p in folder.iterdir() if p.is_file() and _KEY_RE.fullmatch(p.name)}

    bucket = bucket or _bucket()

    keys: set[str] = set()
    try:
        paginator = _get_client().get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket):
            for obj in page.get("Contents", []):
                keys.add(obj["Key"])
    except Exception as exc:
        msg = f"Failed to list files in storage bucket {bucket}: {exc}"
        raise StorageError(msg) from exc
    return keys
