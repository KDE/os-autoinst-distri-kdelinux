# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Stage artifacts from successful test suites and promote them after all flows succeed."""

import os
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from lib.common.log import get_logger
from lib.worker.artifact_bundle import BUNDLE_FILES, Identity
from lib.worker.artifact_download import download_bundle
from lib.worker.artifact_index import decode_json, index_bytes, read_catalog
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


def stage_bundle(store, directory: Path, *, pipeline: str, job: str) -> None:
    """
    Upload a bundle that has been sealed and give it an index to mark it complete.
    """
    pending = safe_key(f"pending/{pipeline}/{job}/{directory.name}-{uuid.uuid4().hex}")

    try:
        # index.json is the last entry in BUNDLE_FILES and marks a complete upload.
        for name in BUNDLE_FILES[:-1]:
            store.upload(directory / name, f"{pending}/{name}")

        store.put_bytes(f"{pending}/index.json", (directory / "index.json").read_bytes())
    except Exception:
        store.delete_tree(pending)
        raise


def discard_pending(store, *, pipeline: str, job: str | None = None) -> None:
    """
    Remove one job's uploads, or the whole pipeline's pending tree.
    """
    prefix = f"pending/{pipeline}"

    if job is not None:
        prefix = f"{prefix}/{job}"

    prefix = safe_key(prefix)

    # Remove directory indexes first so we don't try to promote files
    # that aren't actually there.
    for key in store.find(prefix):
        if key.endswith("/index.json"):
            store.delete(key)

    store.delete_tree(prefix)


def _verify_stored_bundle(
    store,
    source: str,
) -> tuple[Identity, int]:
    """
    Verify artifact files, returning their identity and retention setting.
    """
    # Disks don't fit in /tmp, as this is usually a tmpfs.
    with tempfile.TemporaryDirectory(
        prefix="verify-artifact-",
        dir="/var/tmp",
    ) as temporary:
        directory = Path(temporary)
        identity = download_bundle(store, source, directory)
        metadata = decode_json((directory / "metadata.json").read_bytes(), source)

    keep = metadata.get("keep", 3)

    if type(keep) is not int or keep < 1:
        raise ArtifactError("Artifact retention must be a positive integer")

    return identity, keep


def promote(store, *, pipeline: str) -> int:
    """
    Promote artifacts after all QA flows succeed.
    """
    prefix = safe_key(f"pending/{pipeline}")
    sources = sorted(
        path.removesuffix("/index.json")
        for path in store.find(prefix)
        if path.endswith("/index.json")
    )
    completed: dict[str, str] = {}
    catalogs: dict[str, set[str]] = {}
    retention: dict[str, dict[str, int]] = {}

    # Verify all bundles before publishing them.
    for source in sources:
        identity, keep = _verify_stored_bundle(store, source)
        key = identity.key
        policy = retention.setdefault(identity.branch, {})
        name = identity.artifact_name

        if name in policy and policy[name] != keep:
            raise ArtifactError(f"Conflicting artifact retention policies for {name}")

        policy[name] = keep

        # Reruns can stage several valid bundles for the same artifact key.
        if key in completed:
            continue

        if identity.branch not in catalogs:
            catalogs[identity.branch] = read_catalog(store, identity.branch)

        # Keep an already published artifact, even if a fresh installation has
        # different UUIDs or timestamps. Then validate before it's reused.
        if key in catalogs[identity.branch]:
            source = key

        completed[key] = source
        catalogs[identity.branch].add(key)

    for key, source in completed.items():
        if source != key:
            # Copy the completed bundle index last.
            for name in BUNDLE_FILES:
                store.copy(f"{source}/{name}", f"{key}/{name}")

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
    return len(completed)
