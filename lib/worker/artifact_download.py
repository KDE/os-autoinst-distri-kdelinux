# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Locate artifacts that have been published and download them."""

import shutil
import tempfile
from dataclasses import replace
from pathlib import Path

from lib.worker.artifact_bundle import PAYLOAD, Identity, verify_bundle
from lib.worker.artifact_index import branch_key, read_catalog
from lib.worker.test_manifest import VersionSelector


def download_bundle(
    store,
    prefix: str,
    directory: Path,
    expected: Identity | None = None,
) -> Identity:
    for name in ("index.json", "SHA256SUMS", *PAYLOAD):
        store.download(f"{prefix}/{name}", directory / name)

    return verify_bundle(directory, expected)


def find_artifact(
    store,
    identity: Identity,
    selector: VersionSelector | str,
    target: str | None = None,
) -> Identity | None:
    """Find the newest matching artifact for a version selector."""
    artifacts = read_catalog(store, branch_key(identity.branch))
    versions = sorted({key.split("/")[1] for key in artifacts})

    if selector == VersionSelector.PREVIOUS:
        if target is None:
            raise ValueError("The previous artifact selector requires a target build")

        versions = [version for version in versions if version < target]
    elif selector != VersionSelector.LATEST:
        versions = [version for version in versions if version == selector]

    for version in reversed(versions):
        candidate = replace(identity, build=version)

        if candidate.key in artifacts:
            return candidate

    return None


def restore_artifact(
    store,
    identity: Identity,
    disk: Path,
    firmware: Path,
) -> None:
    """
    Download and verify an artifact already found by find_artifact().
    """
    disk.parent.mkdir(parents=True, exist_ok=True)
    firmware.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        dir=disk.parent,
        prefix="artifact-download-",
    ) as temporary:
        directory = Path(temporary)
        download_bundle(store, identity.key, directory, identity)

        shutil.move(directory / "disk.qcow2", disk)
        shutil.move(directory / "firmware.bin", firmware)
