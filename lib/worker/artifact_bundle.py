# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

"""Identity, capture and hash integrity verification for artifacts."""

import hashlib
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

from lib.common.log import get_logger
from lib.worker.artifact_index import (
    branch_key,
    decode_json,
    index_bytes,
)
from lib.worker.image_storage import ArtifactError, json_bytes

logger = get_logger(__name__)

FORMAT_VERSION = 1
PAYLOAD = ("disk.qcow2", "firmware.bin", "metadata.json")
BUNDLE_FILES = (*PAYLOAD, "SHA256SUMS", "index.json")


def digest(path: Path) -> str:
    logger.info("Hashing %s", path.name)

    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@dataclass(frozen=True)
class Identity:
    """The values giving each artifact its distinct identity."""

    project: str
    branch: str
    build: str
    suite: str
    variant: str
    architecture: str
    variables: dict[str, str | None]
    name: str | None = None

    @property
    def artifact_name(self) -> str:
        return self.name or self.suite

    @property
    def configuration_hash(self) -> str:
        """
        Return the first 16 hex characters of the configuration's SHA-256 hash
        for use in artifact paths.
        """
        fields = asdict(self)

        for key in ("branch", "build", "suite", "name"):
            fields.pop(key)

        return hashlib.sha256(json_bytes(fields)).hexdigest()[:16]

    @property
    def key(self) -> str:
        if not re.fullmatch(r"[0-9]{12}", self.build):
            raise ArtifactError(f"Invalid artifact build {self.build!r}")

        if not re.fullmatch(r"[\w-]+", self.artifact_name):
            raise ArtifactError(f"Invalid artifact name {self.artifact_name!r}")

        return (
            f"{branch_key(self.branch)}/{self.build}/"
            f"{self.artifact_name}/{self.configuration_hash}"
        )

    @classmethod
    def from_metadata(cls, metadata: dict) -> Identity:
        try:
            identity = cls(**metadata["identity"])

            if metadata["format"] != FORMAT_VERSION or metadata["key"] != identity.key:
                raise ValueError("format or key mismatch")
        except (KeyError, TypeError, ValueError) as error:
            raise ArtifactError("Invalid artifact metadata") from error

        return identity


def seal_bundle(
    directory: Path,
    identity: Identity,
    *,
    provenance: dict,
    keep: int = 3,
) -> None:
    """
    Prepare a captured disk and firmware for upload by adding metadata,
    SHA256SUMS, and an index.json listing of the bundle's files.
    """
    metadata = {
        "format": FORMAT_VERSION,
        "identity": asdict(identity),
        "key": identity.key,
        "provenance": provenance,
        "keep": keep,
    }

    (directory / "metadata.json").write_bytes(json_bytes(metadata))

    # Hash the disk, firmware, and metadata so downloads can verify their
    # contents.
    sums = "".join(
        f"{digest(directory / name)}  {name}\n"
        for name in PAYLOAD
    )

    (directory / "SHA256SUMS").write_text(sums)

    if any(path.is_symlink() for path in directory.iterdir()):
        raise ArtifactError("Artifact trees cannot contain symlinks")

    (directory / "index.json").write_bytes(
        index_bytes(files=(*PAYLOAD, "SHA256SUMS"))
    )


def parse_sums(data: bytes) -> dict[str, str]:
    """
    Parse a SHA256SUMS file.
    """
    sums = {}

    try:
        # Each line contains a checksum, two spaces, and a payload filename.
        for line in data.decode("ascii").splitlines():
            checksum, name = line.split("  ", 1)

            # Accept only filenames in a payload.
            if (
                name not in PAYLOAD
                or name in sums
                or not re.fullmatch(r"[0-9a-f]{64}", checksum)
            ):
                raise ValueError(line)

            sums[name] = checksum
    except (ValueError, UnicodeError) as error:
        raise ArtifactError("Invalid artifact SHA256SUMS") from error

    # Require checksums for the disk, firmware, and metadata.
    if set(sums) != set(PAYLOAD):
        raise ArtifactError("Incomplete artifact SHA256SUMS")

    return sums


def verify_bundle(
    directory: Path,
    expected: Identity | None = None,
) -> Identity:
    """
    Check the artifact bundle's directory tree, metadata and hashes,
    then return its identity.
    """
    # Require a directory index including exactly the payload, then verify
    # hashes.
    index = decode_json(
        (directory / "index.json").read_bytes(),
        str(directory),
    )
    if index != {
        "directories": [],
        "files": sorted((*PAYLOAD, "SHA256SUMS")),
    }:
        raise ArtifactError(f"Incomplete artifact bundle {directory}")
    sums = parse_sums((directory / "SHA256SUMS").read_bytes())

    for name, checksum in sums.items():
        if digest(directory / name) != checksum:
            raise ArtifactError(f"Artifact checksum mismatch: {name}")

    # Read the metadata and validate its format and stored identity.
    metadata = decode_json(
        (directory / "metadata.json").read_bytes(),
        str(directory),
    )

    identity = Identity.from_metadata(metadata)

    if expected is not None and identity.key != expected.key:
        raise ArtifactError("Downloaded artifact does not match the requested identity")

    return identity


def capture_bundle(
    disk: Path,
    firmware: Path,
    destination: Path,
) -> None:
    """Copy the disk and firmware before the next suite."""
    logger.info("Copying the disk and firmware to %s", destination)
    destination.mkdir(parents=True, exist_ok=False)

    shutil.copyfile(disk, destination / "disk.qcow2")
    shutil.copyfile(firmware, destination / "firmware.bin")
