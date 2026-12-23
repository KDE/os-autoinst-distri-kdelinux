# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Stage artifacts from successful test suites and promote them after all flows succeed."""

import os
from pathlib import Path
from urllib.parse import urlsplit

from lib.common.log import get_logger
from lib.worker.artifact_bundle import BUNDLE_FILES, Identity
from lib.worker.artifact_index import (
    branch_key,
    decode_json,
    index_bytes,
    read_catalog,
    write_catalog,
)
from lib.worker.artifact_prune import prune_artifacts
from lib.worker.image_storage import ArtifactError, safe_key

logger = get_logger(__name__)


def publishing_enabled() -> bool:
    """
    Allow local mock stores or CI publishing.
    """
    if os.environ.get("MOCK_MODE"):
        # The mock publishes without credentials and a folder instead of a real bucket.
        for setting in ("ARTIFACT_READ_URL", "ARTIFACT_UPLOAD_URL"):
            url = urlsplit(os.environ.get(setting, ""))

            if url.scheme != "file" or url.netloc not in {"", "localhost"}:
                raise ArtifactError("Mock artifacts require local file:// storage URLs")

        return True

    return (
        os.environ.get("CI_COMMIT_REF_PROTECTED") == "true"
        and os.environ.get("TEST_REF_PROTECTED") == "true"
        and os.environ.get("CI_PIPELINE_SOURCE") != "merge_request_event"
        and os.environ.get("TEST_PIPELINE_SOURCE") != "merge_request_event"
        and not os.environ.get("CI_MERGE_REQUEST_IID")
        and bool(os.environ.get("ARTIFACT_UPLOAD_URL"))
        and bool(os.environ.get("ARTIFACT_PUBLISH_REPOSITORY"))
        and bool(os.environ.get("ARTIFACT_PUBLISH_PROJECT"))
        and os.environ.get("TEST_REPOSITORY") == os.environ.get(
            "ARTIFACT_PUBLISH_REPOSITORY"
        )
        and os.environ.get("CI_PROJECT_PATH") == os.environ.get(
            "ARTIFACT_PUBLISH_PROJECT"
        )
    )


def stage_bundle(
    store,
    directory: Path,
    identity: Identity,
    *,
    pipeline: str,
    job: str,
) -> None:
    """
    Upload a bundle that has been sealed to its final location and give it an
    index in the pending tree.
    """
    key = identity.key
    pending = safe_key(f"pending/{pipeline}/{job}")

    # A retried job must not overwrite an artifact that's already in use.
    if key in read_catalog(store, branch_key(identity.branch)):
        logger.info("Artifact %s is already published, skipping upload", key)
        return

    try:
        for name in BUNDLE_FILES:
            store.upload(directory / name, f"{key}/{name}")

        write_catalog(store, pending, read_catalog(store, pending) | {key})
    except Exception:
        store.delete_tree(key)
        raise

    logger.info("Staged artifact %s for promotion after all QA passes", key)


def _pending_artifacts(store, prefix: str) -> set[str]:
    """
    Return the keys of all artifacts listed under a pending prefix.
    """
    artifacts: set[str] = set()

    for index in store.find(prefix):
        artifacts |= read_catalog(store, index.removesuffix("/index.json"))

    return artifacts


def discard_pending(store, *, pipeline: str, job: str | None = None) -> None:
    """
    Remove the unpublished artifacts of one job or the whole pipeline.
    """
    prefix = f"pending/{pipeline}"

    if job is not None:
        prefix = f"{prefix}/{job}"

    prefix = safe_key(prefix)

    for key in _pending_artifacts(store, prefix):
        if key not in read_catalog(store, key.split("/")[0]):
            store.delete_tree(key)

    # Remove the catalogs last so that an interrupted discard can be retried.
    store.delete_tree(prefix)


def promote(store, *, pipeline: str) -> int:
    """
    Publish pending artifacts after all QA flows succeed by adding them to
    their branch's catalog. CI jobs that do this must share a resource group,
    this isn't safe to run concurrently.
    """
    pending = _pending_artifacts(store, safe_key(f"pending/{pipeline}"))
    catalogs: dict[str, set[str]] = {}
    retention: dict[str, dict[str, int]] = {}
    logger.info("Found %d pending artifacts for pipeline %s", len(pending), pipeline)

    for key in pending:
        logger.info("Publishing %s", key)
        branch, _, name, _ = key.split("/")
        metadata = decode_json(store.get_bytes(f"{key}/metadata.json") or b"", key)
        keep = metadata.get("keep", 3)
        policy = retention.setdefault(branch, {})

        if policy.setdefault(name, keep) != keep:
            raise ArtifactError(f"Conflicting artifact retention policies for {name}")

        if branch not in catalogs:
            catalogs[branch] = read_catalog(store, branch)

        catalogs[branch].add(key)

    # Publish one catalog per branch, then clean up expired trees.
    for branch, artifacts in catalogs.items():
        removed = prune_artifacts(store, branch, artifacts, retention[branch])
        logger.info("Pruned %d artifact build trees from branch %s", removed, branch)

    branches = {
        path.split("/")[0]
        for path in store.find()
        if path.count("/") == 1 and path.endswith("/index.json")
    }
    store.put_bytes("index.json", index_bytes(directories=branches - {"pending"}))

    discard_pending(store, pipeline=pipeline)
    return len(pending)
