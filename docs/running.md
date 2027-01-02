# Ways to run muster

There are three ways: the GitHub Action, the bootstrap script in your own repository, and the archive by hand. All of them run the same program and read the same [profile](config.md). They need Python 3.11 or newer without any package, and git for everything that `--base` compares. The order is always the same: the snapshot, the tests, the check.

## The GitHub Action

```yaml
name: tests

on:
  pull_request:

permissions:
  contents: read

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0

      - name: Policy and snapshot
        uses: sharpbitstudio/muster@v0.1.0
        with:
          command: policy
          snapshot: true

      - name: Tests
        run: ./gradlew test jacocoTestReport

      - name: Check
        if: always()
        uses: sharpbitstudio/muster@v0.1.0
        with:
          base: origin/${{ github.base_ref }}
          strict: coverage
```

- **`fetch-depth: 0`** fetches the whole history. Without it git finds no merge base, and [the comparison with the base is left out](exit-codes.md#a-base-that-cannot-be-resolved).
- **The first step** checks the policy, so that an unclassified file fails before the tests start, and writes the [snapshot](adapters.md#the-snapshot-and-the-freshness-checks). Nothing that adds or removes source files may run between it and the tests.
- **`if: always()`** belongs on the check alone. When a test fails, GitHub skips the steps after it; the check is then still useful, since it reports the changes of the policy, the failed and the skipped tests and the lines of the change. It cannot hide the failure: the job stays failed by its test step. The other two steps must not have it: after a failed policy step the tests would run for a report that nothing can be judged against, and a snapshot after a failed step has nothing to be right before.
- `github.base_ref` is set only for pull requests. For a push, leave `base` out or name a ref that fits.
- The result is in the summary of the job and in annotations. The Action needs no token and writes nothing to GitHub through the API.

The Action uses the Python that is already on the runner. If that one is older than 3.11, run `actions/setup-python` first.

### Inputs

| Input | Commands | Meaning |
|---|---|---|
| `command` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`, `version` | The command to run; `check` when it is left out. |
| `base` | `check`, `policy`, `coverage`, `loc`, `tests` | The ref to compare with, such as `origin/main`. |
| `skip` | `check` | The sections to leave out, separated by commas. Not together with `only`. |
| `only` | `check` | The only sections to run, each of them in `check.sections`. |
| `strict` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation` | `true` makes every section strict, a list such as `policy,coverage` only the named ones; `false` is the default. |
| `fail-on-error` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation` | `true` makes an input error fail the step. |
| `baseline` | `check`, `tests` | The JSON envelope of an earlier run, or a number of executed tests. |
| `snapshot` | `policy` | `true` writes the snapshot, at `policy.snapshot` of the profile. |
| `config` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`, `version` | The profile, relative to the root of the repository. |
| `working-directory` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`, `version` | The folder to run in, relative to the workspace. It must be inside the repository to check. |
| `json-out` | `check`, `policy`, `coverage`, `duration`, `loc`, `tests`, `mutation`, `version` | The file for the [JSON envelope](json.md), relative to the working directory. |

An empty input counts as left out. What `strict` and `fail-on-error` change is in [exit-codes.md](exit-codes.md#the-options-that-change-the-exit-code).

Two kinds of errors, both with exit code 2:

- An input that does not go with the command, such as `skip` with `loc`, is an error of muster: it is an annotation and, for every command but `version`, a line in the summary.
- An error of the Action itself is an annotation and, with `json-out`, in that file, [two cases](json.md#how-to-get-it) aside, but not in the summary: a `command` it does not know, a `snapshot` or `fail-on-error` other than `true` and `false`, a control character in an input, a working directory that does not exist, a runner without Python 3.11 or newer.

`coverage-diff` and `mutation-diff` compare the reports of two runs and are not commands of the Action. Run them with the bootstrap or the archive.

## The bootstrap

The bootstrap is one script that you keep in your repository. It downloads the release that your profile pins, checks it and runs it, so everybody and every CI job runs the same muster.

1. Copy `bootstrap/muster.py` of this repository to `tools/muster.py` in yours.
2. Pin a release in the profile:

   ```toml
   [tool]
   version = "0.1.0"
   sha256  = "0000000000000000000000000000000000000000000000000000000000000000"
   ```

   The digest is in `muster.pyz.sha256` of that release. [Verify the archive](#the-archive-by-hand) once before you write it down.
3. Run it, always with `-I`, which keeps Python from loading modules from the folder of the script or from `PYTHONPATH`:

   ```sh
   python -I tools/muster.py check --base origin/main
   ```

Everything after the script name goes to muster as it is, and the exit code of muster comes back.

### The cache

The archive is kept at `<cache>/muster/<version>/<first 16 digits of the SHA-256>/muster.pyz`. The folder `<cache>` is the first of these that is set, on every system, Windows included:

1. the environment variable `MUSTER_CACHE`;
2. the environment variable `XDG_CACHE_HOME`;
3. `.cache` in your home folder.

The variables must hold an absolute path; an empty one counts as not set. With the archive in the cache, no network is needed.

The SHA-256 is checked on every run, before anything of the archive runs, and no option turns that off:

| Case | What happens |
|---|---|
| the cached file is damaged | it is downloaded again and replaced |
| something else is in its place, a folder or a link | exit code 2 |
| the download does not have the pinned SHA-256 | exit code 2, `checksum mismatch`; nothing runs and nothing is stored |
| the download fails or takes too long | exit code 2 |
| the profile is missing, or has no valid `tool.version` and `tool.sha256` | exit code 2 |
| Python is older than 3.11 | exit code 2 |
| muster itself is killed or ends in another unusual way | exit code 3 |

A download may take 120 seconds in all and 30 seconds for each wait on the network, and have at most 20 MiB. There is no retry.

With `--json-out` and `--format json`, these errors come as the JSON envelope, with `muster-bootstrap` as the name of the tool. The bootstrap writes to the file of `--json-out` only when it is new, empty or an earlier envelope: any JSON object with an integer `schema_version` and the `tool.name` `muster` or `muster-bootstrap`.

### A new version

1. Download the new release and [verify it](#the-archive-by-hand).
2. Change `tool.version` and `tool.sha256` in one commit.
3. Run `python -I tools/muster.py version`.

With `--base`, the `policy` section reports the new version as a change of the policy. Another SHA-256 for the same version is flagged as weakening: a release does not change, so somebody should look.

### Limits

The bootstrap reads `--repo`, `--config`, `--json-out` and `--format` from the command line on its own, before muster does. In two odd cases it reads them differently:

- **A command line that starts with `--`.** The bootstrap then sees no options at all, so an error of its own comes as text and not in the file of `--json-out`. Leave the `--` out.
- **A value that looks like an option of muster and has a space**, such as a file named `--skip=a b.toml`. After `--config` the bootstrap takes the value as missing and reads the pin from `muster.toml`. Write it with an equals sign: `--config="--skip=a b.toml"`.

## The archive by hand

Each release has three files: the archive `muster.pyz`, its checksum `muster.pyz.sha256`, and its attestation `muster.pyz.sigstore.json`.

```sh
release=https://github.com/sharpbitstudio/muster/releases/download/v0.1.0
curl -fLO "$release/muster.pyz"
curl -fLO "$release/muster.pyz.sha256"
curl -fLO "$release/muster.pyz.sigstore.json"
```

Check that the download is whole:

```sh
sha256sum -c muster.pyz.sha256
```

Check that the release workflow of this repository built it from the branch `main`, with the [GitHub CLI](https://cli.github.com/manual/gh_attestation_verify). The first command reads the attestation from the file, the second one asks GitHub for it:

```sh
gh attestation verify muster.pyz --repo sharpbitstudio/muster --bundle muster.pyz.sigstore.json \
  --signer-workflow sharpbitstudio/muster/.github/workflows/release.yml --source-ref refs/heads/main
gh attestation verify muster.pyz --repo sharpbitstudio/muster \
  --signer-workflow sharpbitstudio/muster/.github/workflows/release.yml --source-ref refs/heads/main
```

`--source-digest` with the full id of the commit of the tag also ties the archive to that commit.

Then run it in the repository to check:

```sh
python3 -I muster.pyz check --base origin/main
```

The archive does not compare itself with the pin of the profile. When the versions differ, the `policy` section has a warning.

## A local round

```sh
git fetch origin
python -I tools/muster.py policy --snapshot
./gradlew test jacocoTestReport
python -I tools/muster.py check --base origin/main
```

- The working tree counts as it is, with changes that are not committed and with new files that git does not ignore.
- If your build cleans the folder of the snapshot, clean first and write the snapshot after that.
- If `coverage` says that the snapshot is newer than the test run, the build has skipped the tests as up to date. Force them to run.
- To leave out a section whose report you did not make, add `--skip mutation`.

## What to trust

The pin protects against a download that is damaged or replaced: whatever the network or the release page delivers, only the archive with the pinned SHA-256 runs.

It does not protect against the repository it is in. These are trusted as they are:

- the profile with the pin, and the script `tools/muster.py`;
- the Python that runs them;
- the cache folder: whoever can write there while muster starts can replace the archive after its check;
- the checkout as a whole, whose build and tests have run already.

So the bootstrap is no tool for a checkout that you do not know. Whoever can change the files there can change the pin and the script too.

The checksum file beside the archive proves only that the download is whole: whoever could replace the archive could replace that file as well. What ties the archive to this repository is the attestation, and the pin that you wrote into the profile after you verified it.
