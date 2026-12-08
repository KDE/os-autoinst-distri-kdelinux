# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Branch catalogs and selection for artifacts that have been published."""

import json
import re
from urllib.parse import quote

from lib.worker.image_storage import ArtifactError, json_bytes


def branch_key(branch: str) -> str:
    if not branch or branch in {"pending", "index.json"}:
        raise ArtifactError(f"Invalid artifact branch {branch!r}")

    return quote(branch, safe="")


def decode_json(data: bytes, context: str) -> dict:
    try:
        value = json.loads(data)
    except (ValueError, UnicodeError) as error:
        raise ArtifactError(f"Invalid JSON in {context}") from error

    if not isinstance(value, dict):
        raise ArtifactError(f"Expected an object in {context}")

    return value


def index_bytes(directories=(), files=()) -> bytes:
    return json_bytes(
        {
            "directories": sorted(set(directories)),
            "files": sorted(set(files)),
        }
    )


def read_catalog(store, branch: str) -> set[str]:
    """
    Read a branch's published artifact paths and return keys.
    """
    prefix = branch_key(branch)
    key = f"{prefix}/index.json"
    raw = store.get_bytes(key)

    if raw is None:
        return set()

    entries = decode_json(raw, key).get("artifacts")

    if not isinstance(entries, list):
        raise ArtifactError(f"Invalid artifact catalog {key}")

    for entry in entries:
        if not isinstance(entry, str) or not re.fullmatch(
            r"[0-9]{12}/[\w-]+/[0-9a-f]{16}", entry,
        ):
            raise ArtifactError(f"Invalid artifact path in {key}: {entry!r}")

    return {f"{prefix}/{entry}" for entry in entries}


def write_catalog(store, branch: str, artifacts: set[str]) -> None:
    """
    Write a catalog to artifact storage for a branch.
    """
    prefix = branch_key(branch) + "/"
    entries = sorted(key.removeprefix(prefix) for key in artifacts)
    store.put_bytes(
        f"{prefix}index.json",
        json_bytes({"artifacts": entries}),
    )
