# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Bhushan Shah <bhushan.shah@machinesoul.in>
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Artifact handling for CI s3 and local mock filesystem with fspec."""

import json
import os
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

import requests
from aiohttp import ClientError, ClientTimeout
from fsspec import AbstractFileSystem, filesystem
from fsspec.implementations.http import HTTPFileSystem
from fsspec.implementations.local import LocalFileSystem


class ArtifactError(RuntimeError):
    pass


def safe_key(key: str) -> str:
    if not key or key.startswith("/") or "\\" in key:
        raise ArtifactError(f"Invalid artifact path: {key!r}")

    if any(part in {"", ".", ".."} for part in key.split("/")):
        raise ArtifactError(f"Invalid artifact path: {key!r}")

    return key


class ImageStorage:
    def __init__(self, fs: AbstractFileSystem, root: str):
        self.fs = fs
        self.root = root.rstrip("/")

    def _path(self, key: str) -> str:
        """
        Resolve a storage key under the storage root.
        """
        safe_key(key)

        if isinstance(self.fs, HTTPFileSystem):
            # Branch names can have percent escapes in their keys.
            key = quote(key, safe="/")

        path = f"{self.root}/{key}"

        if (
            isinstance(self.fs, LocalFileSystem)
            and not Path(path).resolve().is_relative_to(Path(self.root or "/"))
        ):
            raise ArtifactError(f"Artifact path escapes store: {key!r}")

        return path

    def get_bytes(self, key: str) -> bytes | None:
        """
        Read bytes from a file.
        """
        try:
            return self.fs.cat_file(self._path(key))
        except FileNotFoundError:
            return None
        except (OSError, ClientError) as error:
            raise ArtifactError(f"Cannot read artifact {key}: {error}") from error

    def download(self, key: str, destination: Path) -> None:
        """
        Download an artifact from a location.
        """
        try:
            self.fs.get_file(self._path(key), str(destination))
        except (OSError, ClientError) as error:
            raise ArtifactError(f"Cannot download artifact {key}: {error}") from error

    def put_bytes(self, key: str, data: bytes) -> None:
        """
        Push an artifact to a bucket or the mocked bucket directory.
        """
        path = self._path(key)

        if isinstance(self.fs, LocalFileSystem):
            # Publish local indexes atomically akin to an s3 object write.
            self.fs.pipe_file(path + ".tmp", data)
            self.fs.mv(path + ".tmp", path)
        else:
            self.fs.pipe_file(
                path,
                data,
                ContentType=(
                    "application/json" if key.endswith(".json") else "text/plain"
                ),
                CacheControl=(
                    "no-cache" if key.endswith("index.json")
                    else "max-age=31536000, immutable"
                ),
            )

    def upload(self, path: Path, key: str) -> None:
        """
        Upload a file to a bucket or the mocked bucket directory.
        """
        self.fs.put_file(str(path), self._path(key))

    def copy(self, source: str, destination: str) -> None:
        """
        Copy a file within a bucket or the mocked bucket directory.
        """
        self.fs.cp_file(self._path(source), self._path(destination))

    def delete(self, key: str) -> None:
        try:
            self.fs.rm_file(self._path(key))
        except FileNotFoundError:
            pass

    def find(self, prefix: str = "") -> list[str]:
        """
        List files under a prefix or the whole store.
        """
        path = self._path(prefix) if prefix else (self.root or "/")

        try:
            paths = self.fs.find(path)
        except FileNotFoundError:
            return []

        return [path.removeprefix(self.root + "/") for path in paths]

    def delete_tree(self, prefix: str) -> None:
        """
        Remove a directory tree.
        """
        try:
            self.fs.rm(self._path(prefix), recursive=True)
        except FileNotFoundError:
            pass

        # Sometimes files can be left behind after a bulk delete.
        if self.find(prefix):
            raise ArtifactError(f"Artifact cleanup incomplete: {prefix}")


def reader(url: str) -> ImageStorage:
    """
    Configure HTTP access for reading published artifacts,
    where a file:// URL selects the local mock bucket.
    """
    parsed = urlsplit(url)

    if parsed.scheme == "file" and parsed.netloc in {"", "localhost"}:
        root = Path(unquote(parsed.path)).resolve()
        return ImageStorage(filesystem("file", auto_mkdir=True), str(root))

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ArtifactError("Artifact read URL must use HTTP(S) or local file://")

    fs = filesystem(
        "http",
        encoded=True,
        headers={"Cache-Control": "no-cache"},
        client_kwargs={
            "timeout": ClientTimeout(total=None, sock_connect=15, sock_read=120),
        },
    )
    return ImageStorage(fs, url)


def _upload_credentials() -> dict:
    """Get S3 credentials with a GitLab OIDC token."""
    token_url = os.environ.get("ARTIFACT_TOKEN_URL")
    token = os.environ.get("MINIO_OIDC")

    if not token_url or not token:
        raise ArtifactError("S3 artifact writes require ARTIFACT_TOKEN_URL and MINIO_OIDC")

    try:
        response = requests.post(token_url, data={"token": token}, timeout=(15, 60))
        response.raise_for_status()
        value = response.json()

        credentials = {
            "key": value["AccessKeyId"],
            "secret": value["SecretAccessKey"],
            "token": value["SessionToken"],
        }

        # Check if credentials are incomplete so we aren't falling back to
        # environment credentials.
        if not all(isinstance(value, str) and value for value in credentials.values()):
            raise ValueError("Incomplete artifact upload credentials")

        return credentials

    except (requests.RequestException, ValueError, KeyError, TypeError) as error:
        raise ArtifactError("Cannot obtain artifact upload credentials") from error


def writer(url: str) -> ImageStorage:
    """
    Configure S3 storage for uploading, promoting, and deleting artifacts,
    where S3 uses OIDC credentials and file:// selects the local mock bucket.
    """
    parsed = urlsplit(url)

    if parsed.scheme == "file":
        return reader(url)

    if parsed.scheme != "s3+https" or not parsed.netloc:
        raise ArtifactError("Artifact upload URL must use s3+https:// or local file://")

    root = parsed.path.strip("/")

    if not root:
        raise ArtifactError("Artifact upload URL must include a bucket")

    fs = filesystem(
        "s3",
        endpoint_url="https://" + parsed.netloc,
        config_kwargs={
            "signature_version": "s3v4",
            "s3": {"addressing_style": "path"},
        },
        **_upload_credentials(),
    )
    return ImageStorage(fs, root)


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()
