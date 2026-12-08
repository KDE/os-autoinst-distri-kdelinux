# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2025 Anicaa (Kangwei Zhu) <anicaazhu@gmail.com>
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

import os
import re
from urllib import parse

import requests

from lib.common.log import get_logger

_ISO_PATTERN = re.compile(r"kde-linux_(\d{12})\.iso$")

log = get_logger(__name__)


class DownloadError(Exception):
    """Raised when an error occurs while attempting to download .iso files."""


def channel_url() -> str:
    variant = os.environ.get("VARIANT", "testing")
    return os.environ.get(
        "CHANNEL_URL",
        f"https://kde-linux-images.s3.kde.org/{variant}/",
    )


def download_file(download_url: str, filename: str) -> None:
    log.info(f"Started downloading from: {download_url}")
    with requests.get(download_url, stream=True) as req:
        req.raise_for_status()
        with open(filename, 'wb') as file:
            for chunk in req.iter_content(chunk_size=8192):
                file.write(chunk)
    log.info(f"Downloaded file: {filename}")


def latest_iso_version(*, older_than: str | None = None) -> str:
    """Find the newest public installer, optionally before a target build."""
    checksums_url = parse.urljoin(
        f"{channel_url().rstrip('/')}/",
        "SHA256SUMS",
    )
    resp = requests.get(checksums_url)
    resp.raise_for_status()

    versions = []
    for line in resp.text.splitlines():
        match = _ISO_PATTERN.search(line.strip())
        if match is None:
            continue

        version = match.group(1)
        if older_than is None or version < older_than:
            versions.append(version)

    if not versions:
        if older_than is not None:
            raise DownloadError(f"No public ISO exists before build {older_than}")
        raise DownloadError("No matching public ISO found")

    return max(versions)


def download_specific(build_version: str) -> str:
    if not re.fullmatch(r"[0-9]{12}", build_version):
        raise DownloadError(f"Invalid build version: {build_version!r}")

    filename = f"kde-linux_{build_version}.iso"
    download_url = parse.urljoin(channel_url(), filename)
    download_file(download_url, filename)

    return filename
