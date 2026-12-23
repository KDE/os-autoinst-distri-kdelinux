# SPDX-License-Identifier: GPL-2.0-only OR GPL-3.0-only OR LicenseRef-KDE-Accepted-GPL
# SPDX-FileCopyrightText: 2026 Thomas Duckworth <tduck@filotimoproject.org>
# SPDX-FileCopyrightText: 2026 Bhushan Shah <bhushan.shah@machinesoul.in>

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType


class TestKind(StrEnum):
    OPENQA = "openqa"
    SELENIUM = "selenium"
    PYTHON = "python"


@dataclass(frozen=True)
class Test:
    path: Path
    kind: TestKind
    user: str | None = None
    timeout: int = 90
    artifacts: tuple[str, ...] = ()
    fatal: bool = False
    always_run: bool = False
    override: Path | None = None
    enabled: bool = True
    instance: str | None = None

    @property
    def name(self) -> str:
        return self.instance or self.path.stem

    @property
    def source(self) -> Path:
        return Path("tests") / self.path.with_stem(self.name)


@dataclass(frozen=True)
class ArtifactReference:
    suite: str
    name: str | None = None


class VersionSelector(StrEnum):
    LATEST = "latest"
    PREVIOUS = "previous"


@dataclass(frozen=True)
class ArtifactPolicy:
    push: tuple[ArtifactReference, ...] = ()
    pull: ArtifactReference | None = None
    version: VersionSelector | str | None = None
    keep: int = 3


@dataclass(frozen=True)
class Suite:
    name: str
    action: SuiteAction
    # Can't use a dict here, test order and repeats are meaningful.
    tests: tuple[Test, ...]

    @property
    def enabled_tests(self) -> tuple[Test, ...]:
        return tuple(test for test in self.tests if test.enabled)


class SuiteAction(StrEnum):
    INSTALL = "install"
    UPGRADE = "upgrade"
    TEST = "test"


@dataclass(frozen=True)
class Flow:
    name: str
    suites: list[Suite]
    variables: list[str]
    artifact: ArtifactPolicy = ArtifactPolicy()
    defaults: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class UnitHarness:
    """The state and test harness supplied by the upstream OS manifest."""

    artifact: str
    url: str
    version: VersionSelector | str
    pre: tuple[Test, ...]
    post: tuple[Test, ...]


@dataclass(frozen=True)
class UnitManifest:
    """The app payload and test modules declared in `unit_tests.toml`."""

    project_dir: Path
    test_root: Path
    source: str
    branch: str
    tests: tuple[Test, ...]
    # Exactly one of these is set.
    flatpak_bundle: Path | None
    element: str | None

    @property
    def install_tree(self) -> Path | None:
        """A tarball of the built BuildStream element."""
        if self.element is None:
            return None

        return self.project_dir / "openqa-artifacts" / "install.tar"

    @classmethod
    def load(cls, project_dir: Path, test_root: Path) -> UnitManifest:
        """Load the app's unit test manifest."""
        manifest_path = test_root / "unit_tests.toml"
        data = tomllib.loads(manifest_path.read_text())

        unit = _unit_table(data.get("unit"), "unit")
        harness = _unit_table(unit.get("harness"), "unit.harness")

        if ("flatpak-bundle" in unit) == ("buildstream-element" in unit):
            raise ValueError(
                "unit requires either 'flatpak-bundle' or 'buildstream-element'"
            )

        flatpak_bundle = element = None

        if "buildstream-element" in unit:
            element = _validate_string(unit, "buildstream-element", "unit")
        else:
            bundle_path = _validate_string(unit, "flatpak-bundle", "unit")
            flatpak_bundle = project_dir / bundle_path

            if not flatpak_bundle.is_file():
                raise FileNotFoundError(flatpak_bundle)

        source = _validate_string(harness, "source", "unit.harness")
        branch = _validate_string(harness, "branch", "unit.harness")
        tests = _load_tests(test_root / "tests", unit.get("tests"), "unit.tests")

        return cls(
            project_dir=project_dir,
            test_root=test_root,
            source=source,
            branch=branch,
            tests=tests,
            flatpak_bundle=flatpak_bundle,
            element=element,
        )


@dataclass(frozen=True)
class Manifest:
    """Representation of a tests.toml file and its declared test suites."""

    # All TOML-specific parsing and implementation should live in this class.

    test_root: Path
    name: str
    distri: str
    suites: Mapping[str, Suite]
    flows: Mapping[str, Flow]
    unit_harness: UnitHarness | None = None

    @classmethod  # factory method
    def load(cls, test_root: Path) -> Manifest:
        """
        Load tests.toml and its test sources from a project test root.
        """
        test_root = test_root.expanduser().resolve()
        manifest_path = test_root / "tests.toml"
        data = tomllib.loads(manifest_path.read_text())
        raw_suites = data.get("suites")
        raw_flows = data.get("flows")

        # Global state - this is the name of the OS being tested
        # and the contents of the DISTRI test variable.
        name = _validate_string(data, "name", f"Manifest {manifest_path}")
        distri = _validate_string(data, "distri", f"Manifest {manifest_path}")

        if not isinstance(raw_suites, dict):
            raise TypeError(f"Manifest {manifest_path} must define suites")

        if not isinstance(raw_flows, dict):
            raise TypeError(f"Manifest {manifest_path} must define flows")

        # Validate suites, then load.
        suites: dict[str, Suite] = {}
        for suite_name, settings in raw_suites.items():
            if not isinstance(suite_name, str):
                raise TypeError("Suite names must be strings")
            if not isinstance(settings, dict):
                raise TypeError(f"Suite {suite_name!r} must be a table")
            suites[suite_name] = _load_suite(
                test_root / "tests",
                suite_name,
                settings,
            )

        # Validate flows, then load.
        flows: dict[str, Flow] = {}
        for flow_name, settings in raw_flows.items():
            if not isinstance(flow_name, str):
                raise TypeError("Flow names must be strings")
            if not isinstance(settings, dict):
                raise TypeError(f"Flow {flow_name!r} must be a table")
            flows[flow_name] = _load_flow(flow_name, settings, suites)

        return cls(
            test_root=test_root,
            name=name,
            distri=distri,
            suites=MappingProxyType(suites),  # read-only view over a dict
            flows=MappingProxyType(flows),
            unit_harness=_load_unit_harness(test_root / "tests", data),
        )

    @property
    def test_dir(self) -> Path:
        """Return the directory that test and override paths are relative to."""
        return self.test_root / "tests"

    def suite(self, name: str) -> Suite:
        try:
            return self.suites[name]
        except KeyError as error:
            raise ValueError(f"Unknown test suite {name!r}") from error

    def flow(self, name: str) -> Flow:
        try:
            return self.flows[name]
        except KeyError as error:
            raise ValueError(f"Unknown flow {name!r}") from error

    def all_tests(self) -> tuple[Test, ...]:
        return tuple(test for suite in self.suites.values() for test in suite.tests)


def _validate_string(data: dict[str, object], key: str, prefix: str) -> str:
    """
    Return a field from a parsed manifest after validating.
    """
    value = data.get(key)

    if not isinstance(value, str):
        raise TypeError(f"{prefix} requires string {key!r}")
    if not value:
        raise ValueError(f"{prefix} requires non-empty {key!r}")
    return value


def _unit_table(raw: object, name: str) -> dict:
    if not isinstance(raw, dict):
        raise TypeError(f"{name} must be a table")

    return raw


def _load_unit_harness(source_dir: Path, data: dict) -> UnitHarness | None:
    if "unit" not in data:
        return None

    unit = _unit_table(data["unit"], "unit")

    if "harness" not in unit:
        return None

    harness = _unit_table(unit["harness"], "unit.harness")
    artifact = _unit_table(harness.get("artifact"), "unit.harness.artifact")
    pull = _validate_string(artifact, "pull", "unit.harness.artifact")
    url = _validate_string(artifact, "url", "unit.harness.artifact")

    if not re.fullmatch(r"[\w-]+", pull):
        raise ValueError("unit.harness.artifact.pull must be an artifact name")

    version = _load_artifact_version(artifact.get("version"), "unit.harness")

    if version == VersionSelector.PREVIOUS:
        raise ValueError(
            "unit.harness.artifact.version must be latest or a build number"
        )

    if version is None:
        version = VersionSelector.LATEST

    pre = _load_tests(source_dir, harness.get("pre", []), "unit.harness.pre")
    post = _load_tests(source_dir, harness.get("post", []), "unit.harness.post")

    return UnitHarness(
        artifact=pull,
        url=url,
        version=version,
        pre=pre,
        post=post,
    )


def _load_artifact_version(
    version: object,
    context: str,
) -> VersionSelector | str | None:
    if isinstance(version, str) and version in VersionSelector:
        return VersionSelector(version)

    if version is not None and (
        not isinstance(version, str) or not re.fullmatch(r"[0-9]{12}", version)
    ):
        raise ValueError(
            f"{context} artifact.version must be latest, previous "
            "or a quoted build number"
        )

    return version


def _load_artifact_reference(
    entry: object,
    *,
    suite_key: str,
    context: str,
) -> ArtifactReference:
    if isinstance(entry, str):
        return ArtifactReference(entry)

    if not isinstance(entry, dict) or set(entry) != {"name", suite_key}:
        raise ValueError(
            f"{context} must be a suite name or a table with name and {suite_key}"
        )

    name = entry["name"]
    if not isinstance(name, str) or not re.fullmatch(r"[\w-]+", name):
        raise ValueError(
            f"{context} name must only include letters, digits, underscores, or hyphens"
        )

    suite = entry[suite_key]
    if not isinstance(suite, str):
        raise TypeError(f"{context} {suite_key} must be a suite name")

    return ArtifactReference(suite, name)


def _load_artifact_policy(
    name: str,
    settings: dict,
) -> ArtifactPolicy:
    """
    Parse a validated artifact table into an ArtifactPolicy object.
    """
    raw = settings.get("artifact", {})

    if not isinstance(raw, dict):
        raise TypeError(f"Flow {name!r} artifact must be a table")

    # Filter out unknown/invalid options.
    unknown = set(raw) - {"push", "pull", "version", "keep"}
    if unknown:
        raise ValueError(
            f"Flow {name!r} unknown artifact settings: {sorted(unknown)}"
        )

    push_entries = raw.get("push", [])
    if not isinstance(push_entries, list):
        raise TypeError(f"Flow {name!r} artifact.push must be an array")

    push = tuple(
        _load_artifact_reference(
            entry,
            suite_key="after",
            context=f"Flow {name!r} artifact.push entry",
        )
        for entry in push_entries
    )
    if any(reference.suite not in settings["suites"] for reference in push):
        raise ValueError(f"Flow {name!r} artifact.push must reference its suites")

    push_names = {reference.name or reference.suite for reference in push}
    if len(push_names) != len(push):
        raise ValueError(f"Flow {name!r} duplicate artifact.push name")

    pull = None
    if "pull" in raw:
        pull = _load_artifact_reference(
            raw["pull"],
            suite_key="replaces",
            context=f"Flow {name!r} artifact.pull",
        )

        # The restored state may only replace the first suite.
        if [pull.suite] != settings["suites"][:1]:
            raise ValueError(f"Flow {name!r} may only pull its first suite")

    version = _load_artifact_version(raw.get("version"), f"Flow {name!r}")
    if pull is not None and version is None:
        version = VersionSelector.LATEST

    # Validate retention policy.
    keep = raw.get("keep", 3)

    if type(keep) is not int or keep < 1:
        raise ValueError(f"Flow {name!r} artifact.keep must be a positive integer")

    if "keep" in raw and not push:
        raise ValueError(f"Flow {name!r} artifact.keep requires artifact.push")

    return ArtifactPolicy(
        push=push,
        pull=pull,
        version=version,
        keep=keep,
    )


def _load_flow(
    name: str,
    settings: dict[str, object],
    suites: dict[str, Suite],
) -> Flow:
    """
    Parse a validated flow table into a typed Flow object.
    """
    raw_suites = settings.get("suites")
    variables = settings.get("variables", [])  # this is optional
    defaults = settings.get("defaults", {})

    if not isinstance(raw_suites, list):
        raise TypeError(f"Flow {name!r} must define a suites array")

    if not isinstance(variables, list) or not all(
        isinstance(variable, str) for variable in variables
    ):
        raise TypeError(f"Flow {name!r} variables must be an array of strings")

    if not isinstance(defaults, dict) or not all(
        isinstance(value, str) for value in defaults.values()
    ):
        raise TypeError(f"Flow {name!r} defaults must be a table of strings")

    undeclared_defaults = defaults.keys() - set(variables)
    if undeclared_defaults:
        raise ValueError(
            f"Flow {name!r} sets defaults for undeclared variables: "
            + ", ".join(sorted(undeclared_defaults))
        )

    # Validate suite references, explode if one doesn't exist.
    resolved_suites: list[Suite] = []
    for suite_name in raw_suites:
        if not isinstance(suite_name, str):
            raise TypeError(f"Flow {name!r} suite names must be strings")

        if suite_name not in suites:
            raise ValueError(
                f"Flow {name!r} references unknown suite {suite_name!r}"
            )

        resolved_suites.append(suites[suite_name])

    if any(not re.fullmatch(r"[\w-]+", s) for s in raw_suites):
        raise ValueError(f"Flow {name!r} suite names must only include letters"
                         f", digits, underscores, or hyphens")

    return Flow(
        name=name,
        suites=resolved_suites,
        variables=variables,
        artifact=_load_artifact_policy(name, settings),
        defaults=defaults,
    )


def _load_suite(
    source_dir: Path,
    name: str,
    settings: dict[str, object],
) -> Suite:
    """
    Parse a validated suite table into a typed Suite object.
    """

    action = _validate_string(settings, "action", f"Suite {name!r}")

    tests = _load_tests(source_dir, settings.get("tests"), f"Suite {name!r} tests")
    return Suite(name=name, action=SuiteAction(action), tests=tests)


def _load_tests(
    source_dir: Path,
    entries: object,
    context: str,
) -> tuple[Test, ...]:
    if not isinstance(entries, list):
        raise TypeError(f"{context} must be an array")

    return tuple(_load_test(source_dir, entry) for entry in entries)


def _load_test(source_dir: Path, raw_settings: object) -> Test:
    """
    Validate and convert a raw TOML test into a typed Test object.
    """
    # Ensure the TOML format is a typed dict.
    if not isinstance(raw_settings, dict):
        raise TypeError("Each manifest test must be a table")
    settings = raw_settings.copy()

    # Parse the test path.
    settings["path"] = _test_path(settings.get("path"))

    # Parse the test kind.
    raw_kind = settings.pop("type", None)
    try:
        settings["kind"] = TestKind(raw_kind)
    except (TypeError, ValueError) as error:
        raise ValueError(f"Unsupported test type {raw_kind!r}") from error

    # Check and parse the override path.
    if settings.get("override") is not None:
        settings["override"] = _test_path(settings["override"])
    if "artifacts" in settings:
        artifacts = settings["artifacts"]
        if not isinstance(artifacts, list) or not all(
            isinstance(artifact, str) for artifact in artifacts
        ):
            raise ValueError("Test artifacts must be an array of strings")
        settings["artifacts"] = tuple(artifacts)

    # Pass parsed settings into Test ctor.
    try:
        test = Test(**settings)
    except TypeError as error:
        raise ValueError(f"Invalid test definition {raw_settings!r}") from error

    # Validate the outputted Test ctor.
    if test.kind is not TestKind.OPENQA and test.path.suffix != ".py":
        raise ValueError(f"SUT test must be Python: {test.path}")
    if test.user not in {None, "root", "live", "installed", "plasma_setup"}:
        raise ValueError(f"Unknown test user {test.user!r}")
    if test.instance is not None:
        if not isinstance(test.instance, str) or not re.fullmatch(
            r"[\w-]+", test.instance
        ):
            raise ValueError(f"Invalid test instance {test.instance!r}")
        if test.kind is TestKind.OPENQA:
            raise ValueError("Named instances are only supported for SUT tests")

    # Fail while loading rather than finding out that an implementation is missing
    # during sysext staging or, even worse, after an openQA job is submitted.
    for path in (test.path, test.override):
        if path is not None and not (source_dir / path).is_file():
            raise FileNotFoundError(source_dir / path)

    return test


def _test_path(value: object) -> Path:
    """
    Validate the path to a test.
    """
    if not isinstance(value, str):
        raise TypeError(f"Invalid test path {value!r}")

    path = Path(value)
    if (
        not re.fullmatch(r"[\w./-]+", value)
        or path.is_absolute()
        or ".." in path.parts
        or path.suffix not in {".py", ".pm"}
    ):
        raise ValueError(f"Invalid test path {value!r}")
    return path
