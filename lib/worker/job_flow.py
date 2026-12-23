# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>

import os
import re
import subprocess
import tempfile
import uuid
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from urllib.parse import urlsplit

import requests
from openqa_client.client import OpenQA_Client

import lib.worker.job
import lib.worker.sysext
from lib.common.log import get_logger
from lib.worker import artifact_bundle
from lib.worker.artifact_download import find_artifact, restore_artifact
from lib.worker.artifact_publish import (
    discard_pending,
    publishing_enabled,
    stage_bundle,
)
from lib.worker.download_image import (
    DownloadError,
    channel_url,
    download_file,
    download_specific,
    latest_iso_version,
)
from lib.worker.image_storage import reader, writer
from lib.worker.local_update import (
    LocalUpdateError,
    inspect_build_output,
    serve_local_update,
)
from lib.worker.test_layout import stage_unit_suite, staged_casedir
from lib.worker.test_manifest import (
    Flow,
    Manifest,
    SuiteAction,
    UnitManifest,
    VersionSelector,
)

logger = get_logger(__name__)

_ISO_VERSION_PATTERN = re.compile(r"kde-linux_(\d{12})\.iso$")


class JobFlowError(Exception):
    """Raised when an openQA job flow cannot continue."""


@dataclass(frozen=True)
class BuildUnderTest:
    image: Path | None
    output: str
    build: str


class JobFlow:
    def __init__(
        self,
        client: OpenQA_Client,
        group: str | None,
        worker_class: str | None,
        manifest: Manifest,
        repo_root: Path,
    ) -> None:
        self.client = client
        self.group = group
        self.worker_class = worker_class
        self.manifest = manifest
        self.repo_root = repo_root
        self.parent: int | None = None
        self.tests_failed = False
        self.job_ids: list[int] = []

    def run_job(self, config: lib.worker.job.JobConfig) -> bool:
        """
        Run an openQA job, returning `True` on success.
        """
        config = replace(
            config,
            group=self.group,
            after=self.parent,
            worker_class=self.worker_class,
        )

        with staged_casedir(
            config.name,
            self.manifest,
            repo_root=self.repo_root,
        ) as staged:
            if os.environ.get("MOCK_MODE"):
                _stage_mock_tests(staged.path, self.manifest)
            config = replace(
                config,
                casedir=staged.path,
            )
            current_job = lib.worker.job.Job(self.client, config)
            result = current_job.run()
            self.parent = current_job.job_id
            self.job_ids.append(current_job.job_id)

        match result:
            case lib.worker.job.JobSuccess():
                pass
            case lib.worker.job.JobNonFatalFailure():
                self.tests_failed = True
            case lib.worker.job.JobFatalFailure(reason=reason):
                raise JobFlowError(reason)

        return isinstance(result, lib.worker.job.JobSuccess)


def _find_local_iso(
    *directories: Path,
    older_than: str | None = None,
) -> Path | None:
    """Get the newest eligible ISO from a local directory."""

    for directory in directories:
        images: dict[str, Path] = {}

        for image in directory.glob("*.iso"):
            match = _ISO_VERSION_PATTERN.fullmatch(image.name)
            if match is None or not image.is_file():
                continue

            version = match.group(1)
            if older_than is None or version < older_than:
                images[version] = image

        if images:
            return images[max(images)]

    return None


def _download_image_url(image_url: str) -> Path:
    image_name = Path(urlsplit(image_url).path).name

    if not image_name:
        raise JobFlowError(f"Invalid image URL: {image_url}")

    image_path = Path.cwd() / image_name

    download_file(
        image_url,
        str(image_path),
    )

    return image_path


def _build_from_image(
    image_name: str,
    image: Path | None,
) -> BuildUnderTest:
    output = Path(image_name).stem

    return BuildUnderTest(
        image=image,
        output=output,
        build=output.rsplit("_", 1)[-1],
    )


def _version_from_image(image: Path) -> str:
    match = _ISO_VERSION_PATTERN.fullmatch(image.name)
    if match is None:
        raise JobFlowError(
            f"Could not determine build version from image {image.name}"
        )

    return match.group(1)


def _validate_upgrade_base(
    image: Path,
    target: BuildUnderTest,
) -> Path:
    if _version_from_image(image) >= target.build:
        raise JobFlowError(
            f"Upgrade base {image.name} is not older than target "
            f"{target.build}"
        )

    return image


def _latest_public_version() -> str:
    response = requests.get(
        channel_url().rstrip("/") + "/sysupdate/v2/SHA256SUMS"
    )
    response.raise_for_status()

    versions = re.findall(
        r"kde-linux_([0-9]{12})",
        response.text,
    )

    if not versions:
        raise JobFlowError(
            "Could not determine public version from upstream SHA256SUMS"
        )

    return max(versions)


def _resolve_build_under_test(
    image_dir: Path,
    upgrade: bool,
) -> BuildUnderTest:
    """Identify and resolve the target build without downloading anything yet."""
    image_url = os.environ.get("IMAGE_URL")

    if not upgrade:
        image = _find_local_iso(image_dir, Path.cwd())

        if image is not None:
            return _build_from_image(image.name, image)

    if image_url:
        image_name = Path(urlsplit(image_url).path).name

        if not image_name:
            raise JobFlowError(f"Invalid image URL: {image_url}")

        logger.info("Using %s as the build under test", image_name)
        return _build_from_image(image_name, None)

    if upgrade:
        version = _latest_public_version()
    else:
        version = latest_iso_version()

    logger.info("Using latest public build %s as the build under test", version)
    return BuildUnderTest(
        image=None,
        output=f"kde-linux_{version}",
        build=version,
    )


def _resolve_install_image(
    image_dir: Path,
    build: BuildUnderTest,
    upgrade: bool,
    upgrade_from: Path | None = None,
    selector: VersionSelector | str | None = None,
) -> Path:
    if not upgrade:
        if build.image is not None:
            return build.image

        # Only runs if the installation suite wasn't replaced by an artifact.
        image_url = os.environ.get("IMAGE_URL")

        if image_url:
            return _download_image_url(image_url)

        return Path(download_specific(build.build)).resolve()

    if upgrade_from is not None:
        image = upgrade_from.expanduser()
        image = image.resolve()
        if not image.is_file():
            raise JobFlowError(f"Upgrade base does not exist: {image}")

        logger.info(
            "Using local image %s as the explicit upgrade base",
            image,
        )
        return _validate_upgrade_base(image, build)

    local_dirs: tuple[Path, ...] = (image_dir,)
    if selector is None:
        # A staged target is newer than the public channel.
        local_dirs = (image_dir, Path.cwd())
        selector = VersionSelector.PREVIOUS
        if os.environ.get("STAGING_CHANNEL_URL"):
            selector = VersionSelector.LATEST

    if selector == VersionSelector.PREVIOUS:
        local_image = _find_local_iso(*local_dirs, older_than=build.build)
        if local_image is not None:
            logger.info("Using local ISO %s as the upgrade base", local_image.name)
            return local_image.resolve()

        version = latest_iso_version(older_than=build.build)
    elif selector == VersionSelector.LATEST:
        version = latest_iso_version()
    else:
        version = selector

    if version >= build.build:
        raise JobFlowError(
            f"Upgrade base {version} is not older than target {build.build}"
        )

    for directory in (image_dir, Path.cwd()):
        image = directory / f"kde-linux_{version}.iso"
        if image.is_file():
            logger.info("Using local ISO %s as the upgrade base", image.name)
            return image.resolve()

    return Path(download_specific(version)).resolve()


def _stage_mock_tests(casedir: Path, manifest: Manifest) -> None:
    # Copy test cases to the directory where openQA expects so that the needle
    # editor works.
    destination = Path("/var/lib/openqa/tests") / manifest.distri.lower()
    destination.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            "rsync",
            "-a",
            "--delete",
            "--exclude",
            "*.iso",
            "--exclude",
            "*.img",
            "--exclude",
            "/.*",
            f"{casedir}/",
            destination,
        ],
        check=True,
    )

    subprocess.run(
        [
            "chown",
            "-R",
            "geekotest:geekotest",
            destination,
        ],
        check=True,
    )


def _flavors(
    upgrade: bool,
    suffix: str,
) -> tuple[str, str]:
    if upgrade:
        live = "live-upgrade"
        installed = "installed-upgrade"
    else:
        live = "live"
        installed = "installed"

    return live + suffix, installed + suffix


def _job_group(name: str, upgrade: bool) -> str | None:
    # Mock doesn't have any groups.
    if os.environ.get("MOCK_MODE"):
        return None

    if upgrade:
        return f"{name} Upgrade"

    return f"{name} Installation"


def run_jobs(
    *,
    repo_root: Path,
    image_dir: Path,
    manifest: Manifest,
    flow: Flow,
    worker_class: str | None = None,
    variables: dict[str, str],
    flavor_suffix: str = "",
    upgrade_from: Path | None = None,
    upgrade_to: Path | None = None,
) -> None:
    """Submit and poll all test jobs for a build."""

    image_dir = image_dir.expanduser().resolve()
    mock_mode = bool(os.environ.get("MOCK_MODE"))
    has_upgrade_suite = any(
        suite.action is SuiteAction.UPGRADE for suite in flow.suites
    )

    if (upgrade_from is None) != (upgrade_to is None):
        raise JobFlowError(
            "--upgrade-from and --upgrade-to must be specified together"
        )

    if (upgrade_from is not None) and not has_upgrade_suite:
        raise JobFlowError(
            "--upgrade-from and --upgrade-to require a suite with upgrade action specified"
        )

    unknown_variables = set(variables) - set(flow.variables)
    if unknown_variables:
        raise JobFlowError(
            f"Flow {flow.name!r} does not declare variables: "
            + ", ".join(sorted(unknown_variables))
        )

    # Get flow variables from the environment for CI.
    environment = {
        name: os.environ[name] for name in flow.variables if os.environ.get(name)
    }
    variables = flow.defaults | environment | variables

    if not mock_mode and worker_class is None:
        raise JobFlowError(
            "worker_class is required outside mock mode"
        )

    try:
        target_output = None
        if upgrade_to is not None and upgrade_from is not None:
            target = upgrade_to.expanduser()
            base = upgrade_from.expanduser()
            target_output = inspect_build_output(target)
            target_build = BuildUnderTest(
                image=None,
                output=f"kde-linux_{target_output.version}",
                build=target_output.version,
            )
            upgrade_from = base.resolve()
            if not upgrade_from.is_file():
                raise JobFlowError(
                    f"Upgrade base does not exist: {upgrade_from}"
                )
            _validate_upgrade_base(upgrade_from, target_build)

        update_context = (
            serve_local_update(target_output, Path.cwd())
            if target_output is not None
            else nullcontext(None)
        )

        with update_context as local_update:
            if local_update is not None:
                build = BuildUnderTest(
                    image=None,
                    output=f"kde-linux_{local_update.version}",
                    build=local_update.version,
                )
                sysext_image = lib.worker.sysext.build_sysext(
                    repo_root=repo_root,
                    manifest=manifest,
                    channel_url=local_update.url,
                    disable_caibx=local_update.disable_caibx,
                    verify_updates=False,
                )
            else:
                build = _resolve_build_under_test(image_dir, has_upgrade_suite)
                sysext_image = lib.worker.sysext.build_sysext(
                    repo_root=repo_root,
                    manifest=manifest,
                )

            _run_resolved_jobs(
                repo_root=repo_root,
                image_dir=image_dir,
                manifest=manifest,
                flow=flow,
                variables=variables,
                flavor_suffix=flavor_suffix,
                upgrade=has_upgrade_suite,
                build=build,
                sysext_image=sysext_image,
                worker_class=worker_class,
                upgrade_from=upgrade_from,
            )
    except (LocalUpdateError, DownloadError) as error:
        raise JobFlowError(str(error)) from error


def build_unit(unit: UnitManifest, os_dir: Path) -> None:
    """Build the project's BuildStream element from a checkout."""
    element = unit.element
    install_tree = unit.install_tree

    if element is None or install_tree is None:
        raise JobFlowError("Only projects with a buildstream-element can be built")

    # Ensure openqa-artifacts/ exists for the tarball.
    install_tree.parent.mkdir(exist_ok=True)

    def bst(*arguments: str | Path) -> None:
        subprocess.run(["bst", *arguments, element], cwd=os_dir, check=True)

    try:
        # Build the checkout we have rather than pulling in its source again.
        bst("workspace", "open", "--no-checkout", "--directory", unit.project_dir)

        try:
            bst("build")
            bst("artifact", "checkout", "--force", "--deps=none", "--tar", install_tree)
        finally:
            bst("workspace", "close")
    except subprocess.CalledProcessError as error:
        raise JobFlowError(f"Could not build {element}") from error


def run_unit_jobs(
    *,
    repo_root: Path,
    upstream: Manifest,
    unit: UnitManifest,
    worker_class: str | None = None,
) -> None:
    """Set up the OS harness, running pre, unit, and post tests."""
    if unit.install_tree is not None and not unit.install_tree.is_file():
        raise JobFlowError(f"{unit.install_tree} is missing, run ./qa unit-build first")

    harness = upstream.unit_harness

    if harness is None:
        manifest_path = upstream.test_root / "tests.toml"
        raise JobFlowError(f"{manifest_path} needs a unit.harness table")

    # Find the flow that publishes the harness disk so we're not pulling something
    # that's no longer published by anything.
    producers = []

    for flow in upstream.flows.values():
        for reference in flow.artifact.push:
            artifact_name = reference.name or reference.suite

            if artifact_name == harness.artifact:
                producers.append((flow, reference))

    if len(producers) != 1:
        raise JobFlowError(
            f"Unit harness artifact {harness.artifact!r} needs one publishing flow"
        )

    flow, reference = producers[0]

    branch = os.environ.get("ARTIFACT_BRANCH", unit.branch)
    variant = os.environ.get("VARIANT", "testing")
    # The mock points this at its local bucket.
    artifact_url = os.environ.get("ARTIFACT_READ_URL", harness.url)
    source = reader(artifact_url)

    # Match the defaults for variables from the producing flow so there's no
    # weirdness there.
    artifact_variables = {
        variable: flow.defaults.get(variable)
        for variable in flow.variables
    }

    identity = artifact_bundle.Identity(
        project=upstream.distri,
        branch=branch,
        variant=variant,
        architecture="x86_64",
        suite=reference.suite,
        name=reference.name,
        build="",  # Filled in by find_artifact below.
        variables=artifact_variables,
    )
    published = find_artifact(source, identity, harness.version)

    if published is None:
        raise JobFlowError(
            f"No published {harness.artifact!r} artifact for {branch} ({variant})"
        )

    # Give the job its own copy of the disk, firmware, and sysext.
    # This is so jobs can run in parallel (i.e. in mock), and so each
    # invocation has an unambiguous set of files to clean up.
    suite_name = f"unit-{unit.project_dir.name}"
    work_id = os.environ.get("CI_JOB_ID") or uuid.uuid4().hex
    share = lib.worker.job._OPENQA_SHARE_PATH
    disk = share / f"unit-{work_id}.qcow2"
    firmware = share / f"unit-{work_id}.bin"
    sysext_name = f"unit-{work_id}.img"

    with (
        tempfile.TemporaryDirectory(prefix="openqa-unit-") as temporary,
        ExitStack() as cleanup,
    ):
        cleanup.callback(disk.unlink, missing_ok=True)
        cleanup.callback(firmware.unlink, missing_ok=True)
        cleanup.callback((share / sysext_name).unlink, missing_ok=True)

        work_dir = Path(temporary)

        manifest = stage_unit_suite(
            work_dir / "openqa",
            upstream,
            harness,
            unit,
            suite_name,
        )

        sysext_image = lib.worker.sysext.build_sysext(
            repo_root=repo_root,
            manifest=manifest,
            sysext_image=work_dir / sysext_name,
            flatpak_bundle=unit.flatpak_bundle,
            install_tree=unit.install_tree,
        )

        restore_artifact(source, published, disk, firmware)

        logger.info("Restored %s for %s", published.key, suite_name)

        runner = JobFlow(
            client=OpenQA_Client(
                server=os.environ["OPENQA_HOST_ADDR"],
                scheme=os.environ.get("OPENQA_SCHEME", "https"),
            ),
            group=_job_group(upstream.name, upgrade=False),
            worker_class=worker_class,
            manifest=manifest,
            repo_root=repo_root,
        )

        config = lib.worker.job.JobConfig(
            name=suite_name,
            hdd=disk,
            pflash=firmware,
            sysext=sysext_image,
            build=published.build,
            variant=variant,
            flavor="unit",
            casedir=manifest.test_root,
            distri=manifest.distri,
            variables=flow.defaults,
        )

        runner.run_job(config)

        if runner.tests_failed:
            raise JobFlowError("one or more unit tests failed")


def _run_resolved_jobs(
    *,
    repo_root: Path,
    image_dir: Path,
    manifest: Manifest,
    flow: Flow,
    variables: dict[str, str],
    upgrade: bool,
    flavor_suffix: str,
    build: BuildUnderTest,
    sysext_image: Path,
    worker_class: str | None,
    upgrade_from: Path | None,
) -> None:
    policy = flow.artifact
    branch = os.environ.get("ARTIFACT_BRANCH", "master")
    variant = os.environ.get("VARIANT", "testing")

    source = reader(
        os.environ.get(
            "ARTIFACT_READ_URL",
            "https://s3.kde.org/kde-linux-qa",
        )
    )

    can_push = publishing_enabled()

    # Remember these shared arguments so we're not repeating them every time.
    identity_for = partial(
        artifact_bundle.Identity,
        project=manifest.distri,
        branch=branch,
        variant=variant,
        architecture="x86_64",
        variables={
            variable: variables.get(variable)
            for variable in sorted(flow.variables)
        },
    )

    # Use the CI's own job ID when available.
    work_id = os.environ.get("CI_JOB_ID") or uuid.uuid4().hex
    disk = lib.worker.job._OPENQA_SHARE_PATH / f"{build.output}-{work_id}.qcow2"
    firmware = lib.worker.job._OPENQA_SHARE_PATH / f"firmware-{work_id}.bin"
    live_flavor, installed_flavor = _flavors(upgrade, flavor_suffix)

    runner = JobFlow(
        client=OpenQA_Client(
            server=os.environ["OPENQA_HOST_ADDR"],
            scheme=os.environ.get("OPENQA_SCHEME", "https"),
        ),
        group=_job_group(manifest.name, upgrade),
        worker_class=worker_class,
        manifest=manifest,
        repo_root=repo_root,
    )

    # Read the base build number from an ISO provided or resolve it below.
    base_version = None
    if upgrade_from is not None:
        base_version = _version_from_image(upgrade_from)

    # A matching artifact replaces the first suite.
    published = None
    selector = None

    pull = policy.pull
    if pull is not None and base_version is None:
        assert policy.version is not None
        selector = policy.version
        if not upgrade and selector == VersionSelector.LATEST:
            selector = build.build

        identity = identity_for(
            suite=pull.suite,
            build=build.build,
            name=pull.name,
        )
        published = find_artifact(source, identity, selector, build.build)

        if published is not None:
            base_version = published.build

            if upgrade and base_version >= build.build:
                raise JobFlowError(
                    "Installation base must be older than the upgrade target"
                )

            if not upgrade and base_version != build.build:
                raise JobFlowError(
                    "Installation flow artifact version must match the build under test"
                )

    # List of pending artifacts captured after suite completion.
    pending = []
    state_build = base_version or build.build

    # Run the test flow and its individual suites, capturing artifacts when
    # necessary.
    with (
        # Disks don't fit in /tmp, as this is usually a tmpfs.
        tempfile.TemporaryDirectory(
            prefix="openqa-artifacts-",
            dir="/var/tmp",
        ) as temporary,
        ExitStack() as cleanup,
    ):
        # Remove this flow's private working files on success or failure.
        cleanup.callback(disk.unlink, missing_ok=True)
        cleanup.callback(firmware.unlink, missing_ok=True)

        for position, suite in enumerate(flow.suites):
            # A pulled artifact replaces only the first suite occurrence.
            if published is not None and position == 0:
                restore_artifact(source, published, disk, firmware)
                logger.info(
                    "Restored %s, skipping suite %s",
                    published.key,
                    suite.name,
                )
                if upgrade:
                    logger.info("Upgrade path  [%s] ──▶ [%s]", published.build, build.build)
                continue

            live = None
            job_upgrade = suite.action is SuiteAction.UPGRADE

            # Resolve an ISO or a stored build to upgrade from.
            if suite.action is SuiteAction.INSTALL:
                live = _resolve_install_image(
                    image_dir,
                    build,
                    upgrade,
                    upgrade_from,
                    base_version or selector,
                )
                if not upgrade:
                    build = replace(build, image=live)

                state_build = _version_from_image(live) if upgrade else build.build
                base_version = state_build
                if upgrade:
                    logger.info("Upgrade path  [%s] ──▶ [%s]", base_version, build.build)
            elif job_upgrade:
                state_build = build.build
            elif not disk.is_file():
                raise JobFlowError(
                    f"Suite {suite.name!r} has no installed system to boot"
                )

            # Note down which suites we want to capture as artifacts.
            pushes = [
                reference for reference in policy.push
                if can_push and reference.suite == suite.name
            ]

            # Run the individual test suite.
            success = runner.run_job(
                lib.worker.job.JobConfig(
                    name=suite.name,
                    live=live,
                    upgrade=job_upgrade,
                    flavor=live_flavor if live else installed_flavor,
                    hdd=disk,
                    pflash=firmware,
                    sysext=sysext_image,
                    build=build.build,
                    variant=variant,
                    casedir=manifest.test_root,
                    distri=manifest.distri,
                    variables=variables,
                    export_state=bool(pushes),
                )
            )

            # Capture this suite's output before later suites change the VM.
            # These are not uploaded until flow success.
            if success and not runner.tests_failed:
                for reference in pushes:
                    identity = identity_for(
                        suite=suite.name,
                        build=state_build,
                        name=reference.name,
                    )

                    artifact = Path(temporary) / f"{position}-{identity.artifact_name}"
                    artifact_bundle.capture_bundle(disk, firmware, artifact)
                    pending.append((artifact, identity))

                    logger.info(
                        "Captured artifact %s from %s (build %s)",
                        identity.artifact_name,
                        suite.name,
                        identity.build,
                    )

        if runner.tests_failed:
            raise JobFlowError(
                "one or more jobs had failing tests"
            )

        if pending:
            # The flow passed, so upload artifacts to the pending directory.
            provenance = {
                "flow": flow.name,
                "jobs": runner.job_ids,
                "repository": os.environ.get("TEST_REPOSITORY"),
                "revision": os.environ.get("TEST_REVISION"),
                "runner_revision": subprocess.check_output(
                    [
                        "git",
                        "rev-parse",
                        "HEAD",
                    ],
                    cwd=repo_root,
                    text=True,
                ).strip(),
                "pipeline_url": os.environ.get("CI_PIPELINE_URL"),
                "base_build": base_version,
            }

            store = writer(os.environ["ARTIFACT_UPLOAD_URL"])
            pipeline = os.environ["CI_PIPELINE_ID"]

            try:
                for artifact, identity in pending:
                    artifact_bundle.seal_bundle(
                        artifact,
                        identity,
                        provenance=provenance,
                        keep=policy.keep,
                    )

                    stage_bundle(
                        store,
                        artifact,
                        identity,
                        pipeline=pipeline,
                        job=work_id,
                    )
            except Exception:
                discard_pending(
                    store,
                    pipeline=pipeline,
                    job=work_id,
                )
                raise
