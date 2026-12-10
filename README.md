## os-autoinst-distri-kdelinux
> End-to-end tests for KDE Linux using [openQA](https://open.qa/).

### Development setup

The Python tooling requires Python 3.14 or newer and
[`uv`](https://docs.astral.sh/uv/). Install `uv`, then create and activate the
environment from the repository root:

```bash
uv sync
source .venv/bin/activate
```

The `qa worker` and `qa flow` commands run openQA jobs and are intended
to run inside mock containers or CI rather than on the host system.

See [Running tests locally](#running-tests-locally) for the mock and remote
openQA workflows. For these workflows, there is no need to install `uv` or
create the venv.

### Test layout

KDE Linux tests live in `kde-linux/openqa/tests/`. Its `tests.toml` declares the tests,
the distri name, test suites and test flows.

Every `qa` command that works with tests accepts `--project-dir <checkout>`,
`--var <key>=<value>` and `--flavor-suffix=<value>`.

The project directory defaults to `../kde-linux` when run from this checkout,
or the current directory elsewhere. In mock mode it defaults to `/test-project`,
where the tested checkout is mounted. Tests come from its `openqa/` directory
and local ISOs from `mkosi.output/` or the worker's current directory. The environment 
variables `TEST_PROJECT_OPENQA_DIR` and `TEST_PROJECT_OUTPUT_DIR` override these paths, 
with relative paths starting at the checkout.

`openqa/` contains `tests.toml`, `tests/`, `needles/`, and optional `lib/`.
Test and override paths are relative to `openqa/tests/`.
Project `lib/` files can extend or override this repository's base `lib/`.

`--flavor-suffix` appends a string to the end of the flavor value in the
openQA webUI and is currently used to differentiate encryption runs.

#### Test suites

For KDE Linux, suites are grouped into `install-system`, `upgrade-system`,
and `sanity-test` suites.

```toml
name = "KDE Linux"
distri = "KDE-Linux"

[suites.example]
action = "install"
tests = [
    { path = "common/bootup.py", type = "openqa" },
    { path = "common/basic_test.py", type = "python" },
    { path = "kdelinux/app/firefox.py", type = "selenium", user = "installed", timeout = 180 },
]
```

`openqa` tests run on the host. `selenium` and `python` tests run inside the
SUT, with and without the Selenium runner respectively. Tests run in the
order that they are listed in, including repeats. `enabled = false` keeps a
test declared despite stopping it from being included in the schedule.

SUT tests can set `instance = "instance_name"` to give a specific run its own openQA module name
and JUnit results name. This allows the same source file to run multiple times as different users 
in the same suite.

`action` describes disk interaction. Three options are accepted - `install`, 
`upgrade`, and `test`.

- `install`
  Boots the selected live image, sets the live-install flavor, and creates the installed HDD. Usually the first suite in an
  install flow.

- `upgrade`
  Boots from the already-installed HDD and sets DO_UPGRADE as an openQA test setting. It upgrades that installation using the selected update source.

- `test`
  Boots the existing installed HDD without installation or upgrade flags. This is for post-install or post-upgrade validation.

Before each job, the worker creates a temporary CASEDIR containing only the
selected tests - the original openQA tests and generated `CliTest`
wrappers that call SUT tests. It generates a minimal `main.pm` that calls
`autotest::loadtest` in manifest order, using the user, timeout, flags, and
artifacts previously declared for each SUT test. An explicit `override` path
can be used to select a custom wrapper instead,
with these also living under `tests/` beside their SUT script.
All paths in `tests.toml` are relative to `tests/`.

#### Test flows

Suites are run in the order defined in a test flow. For KDE Linux, flows are
grouped into `install`, `upgrade` and `rolling-upgrade` flows.

The `install` flow, which verifies the current build installs and runs correctly:
```
install-system -> sanity-test
```

The `upgrade` flow, which verifies the current build can be upgraded to from the previous build:
```
install-system (previous build) -> upgrade-system -> sanity-test
```

The `rolling-upgrade` flow runs the same suites as `upgrade`, but starts from an artifact
published by the flow's last successful run, rather than upgrading from a fresh installation.
This preserves changes across successful upgrades, ensuring crucial functionality doesn't silently
break over time for users continuously upgrading their system.

All three flows run for each build, with plain and encrypted installations.
Flows are defined as per the below example:

```toml
[flows.install]
suites = ["install-system", "sanity-test"]
variables = ["FDE_INSTALL"]

[flows.upgrade]
suites = ["install-system", "upgrade-system", "sanity-test"]
variables = ["FDE_INSTALL"]
```

`variables` lists the openQA settings you can set for every job in a flow
with `--var NAME=VALUE`. For example, `--var FDE_INSTALL=1` tells the
KDE Linux install tests to use full-disk encryption.

A flow's `defaults` table supplies string values for names declared in
`variables`. Values passed via `--var` override those defaults.

### Reusable artifacts

An artifact contains a standalone QCOW2 disk and its UEFI variables.
Artifact state is captured upon completion of a test suite.
Subsequent runs can, optionally, restore the artifact instead of rerunning the suite that produced it. If no
artifact is available, the suite runs as normal.

In mock runs, artifacts are not read or written.

#### Naming artifacts

Artifacts can be named with a shorthand based on the suite name:

```toml
[flows.install]
suites = ["install-system", "sanity-test"]
variables = ["FDE_INSTALL"]
artifact.push = ["install-system"]

[flows.upgrade]
suites = ["install-system", "upgrade-system", "sanity-test"]
variables = ["FDE_INSTALL"]
artifact.pull = "install-system"
artifact.version = "previous"
```

To give an artifact its own name, use a table entry explicitly declaring suite relationships:

```toml
[flows.rolling-upgrade]
suites = ["install-system", "upgrade-system", "sanity-test"]
variables = ["FDE_INSTALL", "HDDSIZEGB"]
defaults = { "HDDSIZEGB" = "60" }

artifact.pull = { name = "rolling-system", replaces = "install-system" }
artifact.version = "previous"
artifact.push = [{ name = "rolling-system", after = "upgrade-system" }]
```

| Setting | Definition |
|---|---|
| `artifact.pull = "suite"` | Restore the suite's saved state, skipping the suite run. Run the suite if no matching artifact exists. |
| `artifact.push = ["suite"]` | Capture the state immediately after that suite, using its name. Defaults to an empty array. |
| `artifact.pull = { name = "state", replaces = "suite" }` | Restore `state` instead of running `suite`. Run the suite if no matching artifact exists. |
| `artifact.push = [{ name = "state", after = "suite" }]` | Capture the state after `suite`, using the explicit name `state`. Defaults to an empty array. |
| `artifact.version` | Version of the artifact, which can be `"latest"`, `"previous"`, or an exact quoted build number. Defaults to `"latest"`. |
| `artifact.keep` | Optional positive integer, defining how many published artifacts are to be retained. Defaults to `3`. |

Only the first suite can be replaced, with at most one pull per flow. Artifact
names can only contain letters, digits, underscores, or hyphens, and must be unique.

The `promote-artifacts` job in CI waits for all test flows to pass to promote 
pending artifacts, so broken artifacts are not used for later testing. Failed
CI discards pending artifacts that did not pass testing.

#### Version selection

Version selectors are as follows, using artifacts in the selected branch:

- `"latest"`: the newest published build.
- `"previous"`: the newest published build older than the build under test.
- `"202612010001"`: an exact build version.

An upgrade base must be older than the target. 
Missing artifacts allow installation while errors relating to artifacts 
will fail the run. `--upgrade-from`/`--upgrade-to` inputs take precedence over 
declared version selectors.

#### Artifact bucket layout

Published artifacts have this layout:

```text
index.json
<branch>/index.json
<branch>/<build>/<artifact-name>/<configuration-hash>/index.json
<branch>/<build>/<artifact-name>/<configuration-hash>/metadata.json
<branch>/<build>/<artifact-name>/<configuration-hash>/disk.qcow2
<branch>/<build>/<artifact-name>/<configuration-hash>/firmware.bin
<branch>/<build>/<artifact-name>/<configuration-hash>/SHA256SUMS
pending/<pipeline>/<job>/<bundle>/...
```

`<configuration-hash>` is the first 16 hexadecimal characters of a SHA256 hash
of the artifact configuration. This keeps images with different test configurations
and the same build number separate.

The root `index.json` lists branches. Each branch has one catalog listing its
published artifacts, with paths relative to the branch:

```json
{"artifacts": ["202612010001/install-system/ac433a7589f26d11"]}
```

This ensures that there are no S3 dependencies for simply reading artifacts.

Uploads following individual test flows but gated on all test flows succeeding live
in `pending/`. After all flows complete, artifacts in `pending/` are either promoted 
or pruned, depending on flow success or failure.

Failed promotions keep pending uploads for retry. Use
`./qa artifacts-discard` to remove them explicitly.

#### Retention policy

Declare artifact retention count in a flow:

```toml
[flows.install]
suites = ["install-system", "sanity-test"]
variables = ["FDE_INSTALL"]
artifact.push = ["install-system"]
artifact.keep = 3
```

This declares how many artifacts are kept in the bucket at any one time. Old
artifacts are pruned on each successful CI run after the latest validated artifacts
have been published. This defaults to `3`.

#### CI configuration

Reading always works by default, as it doesn't manipulate S3. Publishing, pruning, 
and pending cleanup only run when both the framework branch and the tested 
repository's branch are protected and the project and repository match the 
configuration. Publishing does not occur for local runs, merge request 
pipelines, forks, and downstream consumers.

| Variable | Meaning |
|---|---|
| `CI_COMMIT_REF_PROTECTED` | GitLab's protected status for the framework branch. Must be `true`. |
| `TEST_REF_PROTECTED` | Forwarded from the tested repository's `CI_COMMIT_REF_PROTECTED` by its trigger job. Must also be `true` |
| `TEST_PIPELINE_SOURCE` | Forwarded from the tested repository's `CI_PIPELINE_SOURCE`. Merge request pipelines cannot publish. |
| `ARTIFACT_PUBLISH_PROJECT` | GitLab project path of the authorized framework instance. |
| `ARTIFACT_PUBLISH_REPOSITORY` | Authorized `TEST_REPOSITORY` URL. |
| `ARTIFACT_BRANCH` | Source project's branch, defaults to `master`.|
| `ARTIFACT_READ_URL` | Public artifact base URL, defaults to `https://s3.kde.org/kde-linux-qa`. |
| `ARTIFACT_UPLOAD_URL` | Artifact s3 write destination, defaults to `s3+https://s3.kde.org/kde-linux-qa`. Must be the same tree as the read URL. |
| `ARTIFACT_TOKEN_URL` | OIDC credential-exchange endpoint, required for S3 credential writes. |

Promote artifacts with `./qa artifacts-promote`, which also applies retention.
Discard pending uploads with `./qa artifacts-discard`.

### App unit tests

An app checkout declares its tests in `openqa/unit_tests.toml`, along with the OS to run them on.

```toml
[unit]
flatpak-bundle = "build/org.example.App.flatpak"
tests = [
    { path = "app_test.py", type = "python", user = "installed" },
]

[unit.harness]
source = "https://invent.kde.org/kde-linux/kde-linux.git"
branch = "master"
```

Test paths are relative to `openqa/tests/`, as per OS testing.

`flatpak-bundle` is the path to the app's Flatpak bundle, relative to the app checkout. 
The runner installs it for the test user after the harness's `pre` tests complete.

`[unit.harness]` chooses the OS, by the repository and branch of its tests.

That OS declares how to run app tests on it in the `[unit.harness]` of its own `tests.toml`.
`artifact` is the installed system to start from, with `artifact.url` being where the OS publishes
its artifacts. The `pre` and `post` tests run before and after those of the app.

```toml
[unit.harness]
artifact.url = "https://s3.kde.org/kde-linux-qa"
artifact.pull = "install-system"
artifact.version = "latest"
pre = [
    { path = "common/bootup.py", type = "openqa" },
    { path = "kdelinux/sddm/sddm_password_login.py", type = "openqa" },
    { path = "common/basic_test.py", type = "python", fatal = true },
    { path = "common/network.py", type = "python", fatal = true },
]
post = [
    { path = "kdelinux/system/collect_logs.py", type = "selenium", override = "kdelinux/system/collect_logs.openqa.py", always_run = true },
    { path = "common/shutdown.py", type = "openqa", always_run = true },
]
```

`./qa unit` checks out the configured repository and branch, or uses a local
checkout passed with `--harness-dir`.

### Running tests locally

To rebuild the sysext without restarting the worker, enter the worker container:

```
./qa-mock enter
```

Then run:

```
./qa build-sysext
```

#### Full local stack (worker + webui)

Spins up a local OpenQA webui and worker together.

1. `TEST_PROJECT_SOURCE` sets the checkout path (defaulting to `../kde-linux`), mounted at `/test-project`. The worker searches `mkosi.output/` and its current directory for the newest ISO, downloading the latest one if neither has an image.
2. Start the stack:
   ```bash
   TEST_PROJECT_SOURCE=~/Projects/kde-linux ./qa-mock up
   ```
3. The web UI is available at http://localhost:1080 once the container is ready. The container sets
   up the worker and test assets but does not submit jobs automatically. You must do this yourself.
4. Open a shell in the container and submit jobs:
   ```bash
   ./qa-mock enter
   ./qa flow install
   # For an encrypted install, add:
   #   --var FDE_INSTALL=1 --flavor-suffix=-encrypted
   ```
   The mock uses `/artifacts/bucket` on a persistent volume, with uploads staged
   under `pending/mock/<job>/<bundle>/`.
   Artifact behaviour otherwise behaves the same as in CI:
   ```bash
   ./qa artifacts-promote  # Run this after the whole batch passes.
   ./qa artifacts-discard  # Run this on failure instead.
   ```
   Only promoted artifacts can be pulled by later runs. No tokens or S3 access
   are needed. `down -v` also removes this local "bucket".

   If accessing a bucket fails, wait for any running flows to finish, then delete 
   the mock bucket from inside the container.
   This deletes all saved VM artifacts in the mock bucket.

   ```bash
   rm -rf -- /artifacts/bucket
   ```
   The next successful flow that captures an artifact recreates the bucket.

   To test an upgrade from a local ISO to a local build, pass the base ISO and
   the mounted `mkosi.output` directory:
   ```bash
   ./qa flow upgrade \
     --upgrade-from /test-project/mkosi.output/kde-linux_202608010001.iso \
     --upgrade-to /test-project/mkosi.output
   ```
   The newest complete build in that directory is exposed to the VM as a
   temporary sysupdate source. It must be newer than the base ISO.

   You can also run `./qa job` to run a specific job (use `./qa job --help` to see its options). Note that
   `sanity-test` needs `install-system` to have run first, because it installs the system to a virtual disk.
5. Tear down when done (this cleans up volumes):
   ```bash
   ./qa-mock down -v
   ```

`./qa-mock` passes any additional arguments to `podman-compose`, so `./qa-mock up -d` etc. all work.

#### Mocking app unit tests

If the mock bucket needs an `install-system` artifact, start the mock with
the KDE Linux checkout using the steps above. Seed it from inside the container.

```sh
./qa flow install
./qa artifacts-promote
```

Build the app and stage the payload declared in `openqa/unit_tests.toml`.
From the framework checkout, start the mock with the app checkout mounted
at `/test-project`.

```sh
TEST_PROJECT_SOURCE=/path/to/my-app ./qa-mock up -d --force-recreate
./qa-mock enter
```

Inside the container, run `qa unit` to fetch the harness and test the app.

```sh
./qa unit
```

#### SSH into the SUT

`./qa build-sysext` generates a temporary keypair for SSH authentication. The 
private key stays on the machine running the worker while the public key is put
into the sysext and is installed for all users. SSH password, keyboard-interactive, 
and challenge-response authentication are disabled, so public-key authentication is 
required to SSH into the SUT.

In the mock setup, the private key is inside the container at
`/tmp/kde-linux-openqa-root-key`. Run `ssh` inside the container:

```bash
podman exec -it openqa-single-instance ssh \
  -i /tmp/kde-linux-openqa-root-key -p 2222 root@127.0.0.1

# The same key works for any and every account
podman exec -it openqa-single-instance ssh \
  -i /tmp/kde-linux-openqa-root-key -p 2222 user@127.0.0.1
```

Otherwise, if `./qa build-sysext` was run locally, run:

```bash
ssh -i /tmp/kde-linux-openqa-root-key -p 2222 user@127.0.0.1
```

The key is generated when `build-sysext` runs and is installed in the SUT when
it boots up.

#### Running a SUT Python `unittest` on your own machine

This assumes you're running KDE Linux, which will have
`selenium-webdriver-at-spi` installed.

From the repository root, create a venv and install the SUT dependency group:

```bash
python3 -m venv --system-site-packages --upgrade-deps ./venv
uv pip install --python ./venv/bin/python --group sut
source ./venv/bin/activate
```

As root, create the directory where the tests write their results:

```bash
mkdir -p /var/log/kde-linux-openqa
chmod 777 /var/log/kde-linux-openqa
```

Then run the desired test:

```bash
PYTHONPATH=. TEST_WITH_CLEAN_HOME=0 TEST_WITH_VIDEO_RECORDER=0 \
  KWIN_PID=$(pgrep -n kwin_wayland) \
  selenium-webdriver-at-spi-run python3 ../kde-linux/openqa/tests/<path>/<name>.py
```

### Integration with GitLab CI

The pipeline has three stages: `validate`, `test`, and `promote`.

| Stage | What it does |
|---|---|
| validate | runs [REUSE](https://reuse.software/) license compliance linting. This is skipped when the pipeline is triggered from another project. |
| test | runs plain and FDE install, upgrade, and rolling-upgrade flows as a parallel matrix against the hosted openQA server. |
| promote | publishes and prunes artifacts on test success, discards them otherwise. This only runs when publishing artifacts is available. |

The test jobs use the upstream `openqa_worker` container image.

#### CI variables

The following variables must be configured in the GitLab project settings, and should be marked as `masked` and `protected`:

| Variable | What it's for |
|---|---|
| `OPENQA_API_KEY` | API key from the openQA web UI |
| `OPENQA_API_SECRET` | Corresponding API secret |

`OPENQA_HOST_ADDR` is hardcoded in `.gitlab-ci.yml` and does not need to be set as a variable.

#### Job groups

Each flow is assigned to its own job group so it gets a separate build overview and the dependency chain stays together. 
These groups should be created on the server beforehand, under a folder named
after the manifest's `name` value:

| Group | Used by |
|---|---|
| `<name> Installation` | standard install and sanity test flow |
| `<name> Upgrade` | upgradeability flow |

The names are derived from `name` in `tests.toml`. If a group doesn't
exist, openQA will simply leave jobs ungrouped without any errors.

#### Triggering from another project

The pipeline is designed to be triggered from the [kde-linux](https://invent.kde.org/kde-linux/kde-linux) CI after a successful image build. When triggered this way, the REUSE lint job is skipped and both test jobs run automatically.

The worker checks out `TEST_REPOSITORY` at `TEST_REVISION`, using the triggering
KDE Linux commit or `master` for standalone runs.

This works through a trigger job in KDE Linux's `.gitlab-ci.yml`:

```yaml
trigger-openqa:
  stage: test
  trigger:
    project: kde-linux/os-autoinst-distri-kdelinux
    branch: master
    strategy: depend
  variables:
    TEST_REPOSITORY: ${CI_PROJECT_URL}.git
    TEST_REVISION: $CI_COMMIT_SHA
    TEST_REF_PROTECTED: $CI_COMMIT_REF_PROTECTED
    TEST_PIPELINE_SOURCE: $CI_PIPELINE_SOURCE
    ARTIFACT_BRANCH: $CI_COMMIT_REF_NAME
```

#### App unit tests in CI

Include `openqa-unit.yml` and set `KDECI_OPENQA_CAPTURE` on the job building the Flatpak:

```yaml
include:
  - project: sysadmin/ci-utilities
    file:
      - /gitlab-templates/flatpak.yml
  - project: sysadmin/ci-utilities
    file: /gitlab-templates/openqa-unit.yml
    inputs:
      needs: [flatpak-amd64]

flatpak-amd64:
  variables:
    KDECI_OPENQA_CAPTURE: "true"
```

Then set `flatpak-bundle = "openqa-artifacts/app.flatpak"` in `openqa/unit_tests.toml`.

The chosen OS needs to have published the artifact its harness starts from.

#### Running manually on a merge request

Test jobs have `when: manual` for merge request pipelines, so they won't consume runner resources automatically. They are to be triggered manually when you need to validate a change against the live openQA server.
