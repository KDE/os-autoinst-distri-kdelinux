# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""
Keep the newest published build versions of an artifact and prune ones older
than the configured retention period.
"""

import re

from lib.worker.artifact_index import write_catalog
from lib.worker.image_storage import ArtifactError


def prune_artifacts(
    store,
    prefix: str,
    artifacts: set[str],
    retention: dict[str, int],
) -> int:
    """
    Prune artifacts older than configured in `artifacts.keep`.
    """
    builds: dict[str, set[str]] = {}

    for key in artifacts:
        _, version, name, _ = key.split("/")
        builds.setdefault(name, set()).add(version)

    for name, keep in retention.items():
        if type(keep) is not int or keep < 1:
            raise ArtifactError("Artifact retention must be a positive integer")

        builds[name] = set(sorted(builds.get(name, set()))[-keep:])

    retained = set()

    for key in artifacts:
        _, version, name, _ = key.split("/")

        if name not in retention or version in builds[name]:
            retained.add(key)

    # Stop advertising old artifacts in the catalog before deleting them,
    # so we don't leave broken leftovers.
    write_catalog(store, prefix, retained)

    # Find expired trees from storage (stuff not in the catalog) so we clean
    # up everything even if previous prunes were interrupted. Keep unlisted
    # builds newer than the latest listed build, as they're probably yet to be
    # published.
    expired = set()

    for path in store.find(prefix):
        parts = path.split("/")

        if len(parts) != 5:
            continue

        _, version, name, _, _ = parts

        if (
            name in retention
            and re.fullmatch(r"[0-9]{12}", version)
            and len(builds[name]) == retention[name]
            and version < min(builds[name])
        ):
            expired.add(f"{prefix}/{version}/{name}")

    for path in sorted(expired):
        store.delete_tree(path)

    return len(expired)
